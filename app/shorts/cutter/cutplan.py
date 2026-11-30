"""Cut planning: full coverage, cuts only in vocal silence."""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

import numpy as np

MAX_CLIP_SECONDS = 58.0
MIN_CLIP_SECONDS = 4.0
PAUSE_CUT_SECONDS = 0.45
MAX_TRUSTED_TRANSCRIPT_GAP_SECONDS = 8.0
PAUSE_WINDOW_CAP_SECONDS = 10.0

# Cut rules (#166). A cut sits in a pause: a stretch that is silent on the
# vocal stem AND between two Whisper words. It is placed at the pause's middle,
# never clamped against a word, and must clear the nearest word by
# CUT_WORD_CLEARANCE on both sides (a middle out of range slides toward it,
# staying that far inside the pause). Best first: a long pause at a sentence
# end, any long pause, then, only when no long pause is in range, a short
# pause. A scene change inside the pause (clear of its edges) beats its middle.
LONG_PAUSE_SECONDS = 0.90
SHORT_PAUSE_SECONDS = PAUSE_CUT_SECONDS
CUT_WORD_CLEARANCE = 0.20
# A tier costs this many seconds of distance from the ideal cut: a sentence-end
# pause 4 s further away still beats a plain long pause.
TIER_PENALTY_SECONDS = 4.0
SCENE_SNAP_BONUS = 1.0
# Fades stay inside the pause: the smaller of this and the pause's half-width.
MAX_FADE_SECONDS = 0.30
SENTENCE_END_MARKS = ".?!।॥…"


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str


@dataclass
class Stanza:
    start: float
    end: float
    text: str
    boundary: str = "end"
    # Audio fade lengths that fit inside the pause each edge sits in; None =
    # the exporter's default.
    fade_in: float | None = None
    fade_out: float | None = None


@dataclass(frozen=True)
class Cut:
    time: float
    kind: str
    fade: float | None = None


@dataclass(frozen=True)
class Gap:
    """A stretch no word covers, between two words or a video edge and a word."""
    start: float
    end: float
    sentence_end: bool        # the word before it ends a sentence
    word_before: bool
    word_after: bool

    @property
    def bounded(self) -> bool:
        return self.word_before and self.word_after


def word_gaps(units: list[TranscriptSegment], duration: float) -> list[Gap]:
    """Every stretch of the video no word covers, in order."""
    words = sorted((u for u in units if u.end > u.start and u.text.strip()),
                   key=lambda u: (u.start, u.end))
    gaps: list[Gap] = []
    cursor, previous = 0.0, None

    def ends_sentence(word) -> bool:
        return word is not None and word.text.strip()[-1:] in SENTENCE_END_MARKS

    for word in words:
        if word.start > cursor:
            gaps.append(Gap(cursor, word.start, ends_sentence(previous),
                            previous is not None, True))
        if word.end > cursor:
            cursor, previous = word.end, word
    if duration > cursor:
        gaps.append(Gap(cursor, duration, ends_sentence(previous),
                        previous is not None, False))
    return gaps


@dataclass(frozen=True)
class Pause:
    start: float
    end: float
    gap: Gap


def pauses(gaps: list[Gap], silence: list[tuple[float, float]] | None) -> list[Pause]:
    """Pauses at least SHORT_PAUSE_SECONDS long: silence on the vocal stem
    inside a word gap. Without vocal data, the word gaps themselves, if both
    sides are words and the gap is short enough to trust."""
    found: list[Pause] = []
    if silence is None:
        for gap in gaps:
            if gap.bounded and SHORT_PAUSE_SECONDS <= gap.end - gap.start \
                    <= MAX_TRUSTED_TRANSCRIPT_GAP_SECONDS:
                found.append(Pause(gap.start, gap.end, gap))
        return found
    windows = sorted(silence)
    for gap in gaps:
        for a, b in windows:
            lo, hi = max(a, gap.start), min(b, gap.end)
            if hi - lo >= SHORT_PAUSE_SECONDS:
                found.append(Pause(lo, hi, gap))
    return found


def _pause_cuts(found: list[Pause], scenes: list[float], low: float, high: float,
                use_scenes: bool) -> list[tuple[int, float, Cut]]:
    """(class, penalty, cut) for every pause cut in [low, high]: class 0 = a
    long pause, 1 = a short one; the penalty orders them within a class."""
    candidates: list[tuple[int, float, Cut]] = []
    for pause in found:
        length = pause.end - pause.start
        if length >= LONG_PAUSE_SECONDS and pause.gap.sentence_end:
            cls, penalty, kind = 0, 0.0, "sentence"
        elif length >= LONG_PAUSE_SECONDS:
            cls, penalty, kind = 0, TIER_PENALTY_SECONDS, "pause"
        else:
            cls, penalty, kind = 1, 0.0, "short-pause"
        # The middle, or the nearest point in range that stays well inside
        # the pause (CUT_WORD_CLEARANCE from its edges, so from the words too).
        lo = max(low, pause.start + CUT_WORD_CLEARANCE)
        hi = min(high, pause.end - CUT_WORD_CLEARANCE)
        if lo <= hi:
            point = round(clamp((pause.start + pause.end) / 2, lo, hi), 3)
            edge = min(point - pause.start, pause.end - point)
            candidates.append((cls, penalty, Cut(point, kind, min(MAX_FADE_SECONDS, edge))))
        if not use_scenes:
            continue
        for scene in scenes:
            edge = min(scene - pause.start, pause.end - scene)
            if low <= scene <= high and edge >= CUT_WORD_CLEARANCE:
                candidates.append((cls, penalty - SCENE_SNAP_BONUS,
                                   Cut(scene, f"{kind}-scene", min(MAX_FADE_SECONDS, edge))))
    return candidates


def _region(gap: Gap, low: float, high: float) -> tuple[float, float] | None:
    """Where a cut may go in `gap` within [low, high]: clear of its words by
    CUT_WORD_CLEARANCE, or its middle when it is too narrow for that."""
    a, b = max(gap.start, low), min(gap.end, high)
    if b <= a:
        return None
    lo = max(a, gap.start + CUT_WORD_CLEARANCE) if gap.word_before else a
    hi = min(b, gap.end - CUT_WORD_CLEARANCE) if gap.word_after else b
    if lo > hi:
        lo = hi = (a + b) / 2
    return lo, hi


def _quietest(lo: float, hi: float, envelope: np.ndarray | None, hop: float,
              default: float) -> tuple[float, float]:
    """(time, level): the vocal envelope's quietest instant in [lo, hi];
    without an envelope, `default` clamped into it at level 0."""
    if envelope is not None and len(envelope):
        i0 = max(0, int(math.ceil(lo / hop)))
        i1 = min(len(envelope), int(hi / hop) + 1)
        if i0 < i1:
            index = i0 + int(np.argmin(envelope[i0:i1]))
            return clamp(index * hop, lo, hi), float(envelope[index])
    return clamp(default, lo, hi), 0.0


def _forced(gap: Gap, time: float) -> Cut:
    clearance = min(time - gap.start if gap.word_before else MAX_FADE_SECONDS,
                    gap.end - time if gap.word_after else MAX_FADE_SECONDS)
    return Cut(round(time, 3), "forced", max(0.02, min(MAX_FADE_SECONDS, clearance)))


def _forced_cut(gaps: list[Gap], ideal: float, low: float, high: float,
                envelope: np.ndarray | None, hop: float) -> Cut:
    """No pause in reach: a word gap in range, never inside a word. With a
    vocal envelope, the gap point quietest on the stem (a gap Whisper left
    over speech it missed is loud there); without one, the widest gap."""
    best: tuple | None = None
    for gap in gaps:
        region = _region(gap, low, high)
        if region is None:
            continue
        time, level = _quietest(*region, envelope, hop, ideal)
        key = (level, -(min(gap.end, high) - max(gap.start, low)), abs(time - ideal))
        if best is None or key < best[0]:
            best = (key, gap, time)
    if best is None:
        return Cut(clamp(ideal, low, high), "forced", None)
    return _forced(best[1], best[2])


def choose_cut(
    gaps: list[Gap],
    found: list[Pause],
    scenes: list[float],
    ideal: float,
    windows: list[tuple[float, float]],
    envelope: np.ndarray | None = None,
    hop: float = 0.05,
    use_scenes: bool = True,
) -> Cut:
    """The best cut near `ideal`. A long pause anywhere in the widest window
    beats a short one; within a class, `windows` widen in order and the first
    holding a candidate decides. No pause at all: a forced cut in the widest."""
    for cls in (0, 1):
        for low, high in windows:
            candidates = [c for c in _pause_cuts(found, scenes, low, high, use_scenes)
                          if c[0] == cls]
            if candidates:
                return min(candidates, key=lambda c: (c[1] + abs(c[2].time - ideal),
                                                      abs(c[2].time - ideal)))[2]
    low, high = windows[-1]
    return _forced_cut(gaps, ideal, low, high, envelope, hop)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high))


def join_timed_text(items: list[TranscriptSegment]) -> str:
    """Preserve Whisper's leading spaces while also handling languages without them."""
    result = ""
    for item in items:
        value = item.text.strip()
        if not value:
            continue
        if not result:
            result = value
        elif item.text[:1].isspace() or value[:1] in ".,!?;:)]}।॥":
            result += item.text
        else:
            result += " " + value
    return result.strip()


def balanced_boundaries(duration: float, max_seconds: float) -> list[float]:
    """
    Return a safe, balanced timeline that covers 0..duration with no clip longer
    than max_seconds. For example, 185 seconds with a 58-second maximum becomes
    roughly 46, 46, 46, 47 rather than 58, 58, 58, 11.
    """
    if duration <= 0:
        return [0.0, 0.1]

    count = max(1, int(math.ceil(duration / max_seconds)))
    return [duration * index / count for index in range(count + 1)]


def text_for_interval(
    units: list[TranscriptSegment],
    start: float,
    end: float,
    fallback: str,
) -> str:
    """Build a label/transcript snippet for one full-coverage output clip."""
    items = [
        unit for unit in units
        if unit.end > start and unit.start < end
    ]
    text = join_timed_text(items)
    return text or fallback


def full_coverage_stanzas(
    units: list[TranscriptSegment],
    duration: float,
    max_seconds: float,
    silence: list[tuple[float, float]] | None = None,
    scene_times: list[float] | tuple = (),
    envelope: np.ndarray | None = None,
    hop: float = 0.05,
    prefer_visual_beats: bool = True,
    short_silence: list[tuple[float, float]] | None = None,
) -> list[Stanza]:
    max_seconds = clamp(float(max_seconds or MAX_CLIP_SECONDS), 15.0, MAX_CLIP_SECONDS)
    if duration <= 0:
        return [Stanza(0.0, 0.1, "Empty video", "safety")]

    base = balanced_boundaries(duration, max_seconds)
    segment_count = len(base) - 1
    pause_window = min(PAUSE_WINDOW_CAP_SECONDS, max_seconds * 0.22)
    gaps = word_gaps(units, duration)
    found = pauses(gaps, None if silence is None
                   else list(silence) + list(short_silence or []))
    scenes = sorted(float(t) for t in scene_times)
    normalised: list[tuple[float, str]] = [(0.0, "start")]
    fades: list[float | None] = [None]

    for index in range(1, segment_count):
        ideal = base[index]
        previous = normalised[-1][0]
        remaining = segment_count - index
        earliest = max(previous + MIN_CLIP_SECONDS, duration - remaining * max_seconds)
        latest = min(previous + max_seconds, duration - remaining * MIN_CLIP_SECONDS)
        near = (max(earliest, ideal - pause_window), min(latest, ideal + pause_window))
        cut = choose_cut(gaps, found, scenes, ideal, [near, (earliest, latest)],
                         envelope, hop, use_scenes=prefer_visual_beats)
        normalised.append((cut.time, cut.kind))
        fades.append(cut.fade)

    normalised.append((duration, "end"))
    fades.append(None)

    # --- assembly + full-coverage repair guard: copied VERBATIM from the old
    # main.py full_coverage_stanzas (lines 969–1038), unchanged ---
    stanzas: list[Stanza] = []
    for index in range(len(normalised) - 1):
        start = normalised[index][0]
        end = normalised[index + 1][0]
        boundary = normalised[index + 1][1]

        if end - start > max_seconds:
            end = min(duration, start + max_seconds)
            boundary = "safety"
        if end - start < 0.10:
            continue

        label = f"Rhyme Short {index + 1}"
        stanzas.append(
            Stanza(
                round(start, 3),
                round(end, 3),
                text_for_interval(units, start, end, label),
                boundary,
                fades[index],
                fades[index + 1] if boundary != "safety" else None,
            )
        )

    if not stanzas:
        stanzas = [Stanza(0.0, duration, "Rhyme Short 1", "safety")]

    # Final full-coverage guard. It preserves every frame from 0 to duration,
    # even with weak audio/visual recognition or imperfect timestamps.
    repaired: list[Stanza] = []
    cursor = 0.0
    for index, stanza in enumerate(stanzas, start=1):
        end = duration if index == len(stanzas) else stanza.end
        end = min(duration, max(cursor + 0.10, end))

        while end - cursor > max_seconds + 0.001:
            piece_end = min(duration, cursor + max_seconds)
            repaired.append(
                Stanza(
                    round(cursor, 3),
                    round(piece_end, 3),
                    text_for_interval(units, cursor, piece_end, f"Rhyme Short {len(repaired) + 1}"),
                    "safety",
                )
            )
            cursor = piece_end

        repaired.append(
            Stanza(
                round(cursor, 3),
                round(end, 3),
                stanza.text or f"Rhyme Short {len(repaired) + 1}",
                stanza.boundary,
                stanza.fade_in if abs(cursor - stanza.start) < 0.001 else None,
                stanza.fade_out if abs(end - stanza.end) < 0.001 else None,
            )
        )
        cursor = end

    if repaired[-1].end < duration - 0.01:
        start = repaired[-1].end
        while start < duration - 0.01:
            end = min(duration, start + max_seconds)
            repaired.append(
                Stanza(
                    round(start, 3),
                    round(end, 3),
                    text_for_interval(units, start, end, f"Rhyme Short {len(repaired) + 1}"),
                    "safety",
                )
            )
            start = end

    return [item for item in repaired if item.end - item.start >= 0.10]


DOWNBEAT_LEAD_MIN = 0.3
DOWNBEAT_LEAD_MAX = 1.2
ONSET_LEAD_SECONDS = 0.4
END_DECAY_SECONDS = 0.5
END_EXTEND_MAX_SECONDS = 1.5


def finesse_boundaries(
    start: float,
    end: float,
    silence: list[tuple[float, float]],
    downbeats: list[float],
    duration: float,
) -> tuple[float, float, str, str]:
    """start = stanza vocal onset, end = stanza vocal offset. Walk the start
    back onto a downbeat (a breath of lead-in, on the beat) and the end out to
    the next downbeat while the rhyme decays. Never leave vocal silence."""
    lead_zone = next(((a, min(b, start)) for a, b in silence
                      if a <= start <= b + 0.1), None)
    new_start, start_kind = max(0.0, start - ONSET_LEAD_SECONDS), "onset"
    if lead_zone:
        new_start = clamp(new_start, lead_zone[0], start)
    lead_beats = [b for b in downbeats
                  if DOWNBEAT_LEAD_MIN <= start - b <= DOWNBEAT_LEAD_MAX
                  and (lead_zone is None or b >= lead_zone[0])]
    if lead_beats and lead_zone:
        new_start, start_kind = max(lead_beats), "downbeat"

    tail_zone = next(((max(a, end), b) for a, b in silence
                      if a - 0.1 <= end <= b), None)
    new_end, end_kind = min(duration, end + END_DECAY_SECONDS), "decay"
    if tail_zone:
        new_end = clamp(new_end, end, tail_zone[1])
    tail_beats = [b for b in downbeats
                  if 0.0 < b - end <= END_EXTEND_MAX_SECONDS
                  and tail_zone is not None and b <= tail_zone[1]]
    if tail_beats:
        new_end, end_kind = min(tail_beats), "downbeat"

    return round(new_start, 3), round(new_end, 3), start_kind, end_kind


def pad_clip(
    start: float,
    end: float,
    silence: list[tuple[float, float]],
    min_seconds: float,
    duration: float,
) -> tuple[float, float]:
    """Stretch a short clip toward min_seconds by taking instrumental lead-in/
    lead-out from the silence windows its boundaries sit in (a human editor
    pads a short hook the same way). Video edges count as available room.
    Best effort: never leaves the windows, may still come up short."""
    front_window = next(((a, b) for a, b in silence if a <= start <= b + 0.05),
                        None)
    back_window = next(((a, b) for a, b in silence if a - 0.05 <= end <= b),
                       None)
    front_limit = front_window[0] if front_window else start
    if front_limit <= 0.05 or start <= 0.05:
        front_limit = 0.0
    back_limit = back_window[1] if back_window else end
    back_limit = min(back_limit, duration)

    deficit = min_seconds - (end - start)
    if deficit <= 0:
        return start, end
    front_room = start - front_limit
    back_room = back_limit - end
    take_front = min(front_room, deficit / 2)
    take_back = min(back_room, deficit - take_front)
    take_front = min(front_room, deficit - take_back)  # rebalance leftovers
    return round(start - take_front, 3), round(end + take_back, 3)


# --- episode mode: animated series episodes, cut front to back -------------
# A rhyme gets its best moments picked (highlights); an episode is a story, so
# it is walked sequentially and every stretch becomes a Short of 35-58 s, each
# cut placed in a dialogue pause near the target length (#166).
EPISODE_MIN_SECONDS = 35.0
EPISODE_MAX_SECONDS = 58.0
EPISODE_TARGET_SECONDS = 47.0
# The first search window around the target; it widens to min..max when it
# holds no pause.
EPISODE_NEAR_SECONDS = 5.5
# No cut leaves less than this of the episode after it, so the last Short is
# never a stub (an end card rides along with the clip before it).
EPISODE_MIN_TAIL_SECONDS = 20.0
# The episode's cuts are planned together (`_plan_episode`): the cheapest set
# of cuts keeping every clip in range. A cut costs its kind (`_pause_cuts`'
# penalty, plus SHORT_PAUSE_PENALTY for a short pause, FORCED_PENALTY and up for a
# forced one), and each clip but the last costs its distance from the target
# length in seconds. So a clean cut is worth a clip a few seconds off target,
# and a forced cut is taken only when no chain of pauses spans the episode.
SHORT_PAUSE_PENALTY = 12.0
FORCED_PENALTY = 100.0
FORCED_LOUDNESS_PENALTY = 50.0    # times the stem's level at the cut over its p95
FORCED_GRID_SECONDS = 1.0      # forced candidates: the quietest point per second
FORCED_NARROW_PENALTY = 20.0      # a forced cut in a gap narrower than 2 x clearance


def _episode_candidates(
    gaps: list[Gap],
    found: list[Pause],
    scenes: list[float],
    duration: float,
    envelope: np.ndarray | None,
    hop: float,
) -> list[tuple[float, Cut]]:
    """(cost, cut) for every place an episode cut may go."""
    candidates = [(penalty + (SHORT_PAUSE_PENALTY if cls else 0.0), cut)
                  for cls, penalty, cut in _pause_cuts(found, scenes, 0.0, duration, True)]
    loud = float(np.percentile(envelope, 95)) if envelope is not None and len(envelope) else 0.0
    for gap in gaps:
        region = _region(gap, 0.0, duration)
        if region is None:
            continue
        lo, hi = region
        start = lo
        while True:
            stop = min(hi, start + FORCED_GRID_SECONDS)
            time, level = _quietest(start, stop, envelope, hop, (start + stop) / 2)
            cost = FORCED_PENALTY + (FORCED_LOUDNESS_PENALTY * level / loud if loud > 0 else 0.0)
            width = gap.end - gap.start
            cost += FORCED_NARROW_PENALTY * max(0.0, 1 - width / (2 * CUT_WORD_CLEARANCE))
            candidates.append((cost, _forced(gap, time)))
            if stop >= hi:
                break
            start = stop
    return candidates


def _plan_episode(
    candidates: list[tuple[float, Cut]],
    duration: float,
    min_seconds: float,
    max_seconds: float,
    target_seconds: float,
    min_tail_seconds: float,
) -> list[Cut] | None:
    """The cheapest chain of cuts from 0 to `duration` with every clip in
    min..max and the last one min_tail..max; None when there is none."""
    best: dict[float, tuple[float, Cut]] = {}
    for cost, cut in candidates:
        if 0.0 < cut.time < duration and (cut.time not in best or cost < best[cut.time][0]):
            best[cut.time] = (cost, cut)
    nodes = [(0.0, Cut(0.0, "start"))] + [best[t] for t in sorted(best)]
    times = [cut.time for _cost, cut in nodes]
    total = [math.inf] * len(nodes)
    back = [-1] * len(nodes)
    total[0] = 0.0
    for i in range(1, len(nodes)):
        lo = bisect_left(times, times[i] - max_seconds)
        hi = bisect_right(times, times[i] - min_seconds)
        for j in range(lo, hi):
            if total[j] == math.inf:
                continue
            value = total[j] + nodes[i][0] + abs(times[i] - times[j] - target_seconds)
            if value < total[i]:
                total[i], back[i] = value, j
    ends = [i for i in range(len(nodes))
            if total[i] < math.inf
            and min_tail_seconds <= duration - times[i] <= max_seconds]
    if not ends:
        return None
    i = min(ends, key=lambda k: total[k])
    chain: list[Cut] = []
    while i > 0:
        chain.append(nodes[i][1])
        i = back[i]
    return list(reversed(chain))


def episode_stanzas(
    units: list[TranscriptSegment],
    duration: float,
    silence: list[tuple[float, float]] | None = None,
    scene_times: list[float] | tuple = (),
    short_silence: list[tuple[float, float]] | None = None,
    envelope: np.ndarray | None = None,
    hop: float = 0.05,
    min_seconds: float = EPISODE_MIN_SECONDS,
    max_seconds: float = EPISODE_MAX_SECONDS,
    target_seconds: float = EPISODE_TARGET_SECONDS,
    min_tail_seconds: float = EPISODE_MIN_TAIL_SECONDS,
) -> list[Stanza]:
    """Walk an episode start to end and cut it into consecutive clips of
    min_seconds..max_seconds, as many as the episode holds. Only the last clip
    may be shorter, and never under min_tail_seconds. A video no longer than
    max_seconds is one clip. The cuts are planned together, so an earlier cut
    moves to let a later one land in a pause (`_plan_episode`)."""
    if duration <= 0:
        return []
    gaps = word_gaps(units, duration)
    found = pauses(gaps, None if silence is None
                   else list(silence) + list(short_silence or []))
    scenes = sorted(float(t) for t in scene_times)
    cuts: list[Cut] = [Cut(0.0, "start")]
    planned = None
    # With no pause anywhere every cut would be forced, and the planner would
    # only stretch clips to cut less often; cut at the target length instead.
    if duration > max_seconds and found:
        planned = _plan_episode(
            _episode_candidates(gaps, found, scenes, duration, envelope, hop),
            duration, min_seconds, max_seconds, target_seconds, min_tail_seconds)
    if planned is not None:
        cuts += planned
    else:
        # No chain fits (a video barely over max_seconds with words wall to
        # wall): cut greedily, front to back.
        cursor = 0.0
        while duration - cursor > max_seconds:
            remaining = duration - cursor
            target = target_seconds
            if remaining < target_seconds + min_seconds:
                target = clamp(remaining / 2, min_seconds, max_seconds)
            ideal = cursor + target
            earliest = cursor + min_seconds
            latest = max(earliest, min(cursor + max_seconds, duration - min_tail_seconds))
            near = (max(earliest, ideal - EPISODE_NEAR_SECONDS),
                    min(latest, ideal + EPISODE_NEAR_SECONDS))
            cut = choose_cut(gaps, found, scenes, ideal, [near, (earliest, latest)],
                             envelope, hop)
            cuts.append(cut)
            cursor = cut.time
    cuts.append(Cut(duration, "end"))

    stanzas: list[Stanza] = []
    for index in range(len(cuts) - 1):
        start, end = cuts[index].time, cuts[index + 1].time
        stanzas.append(Stanza(
            round(start, 3), round(end, 3),
            text_for_interval(units, start, end, f"Episode Short {index + 1}"),
            cuts[index + 1].kind, cuts[index].fade, cuts[index + 1].fade,
        ))
    return stanzas

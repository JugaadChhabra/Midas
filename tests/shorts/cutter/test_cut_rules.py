"""Cut rules (#166): every cut in a pause, never inside or against a word.

Words are Whisper word timings, silence is the vocal stem's quiet stretches.
"""
import json
import random
from pathlib import Path

import pytest

from app.shorts.cutter.cutplan import (
    CUT_WORD_CLEARANCE, EPISODE_MAX_SECONDS, EPISODE_MIN_SECONDS, MAX_FADE_SECONDS,
    TranscriptSegment, choose_cut, episode_stanzas, full_coverage_stanzas, pauses,
    word_gaps,
)

FIXTURE = Path(__file__).with_name("char_dost_cut_fixture.json")


def W(start, end, text="शब्द"):
    return TranscriptSegment(start, end, text)


def speech(duration, seed=7, pause_every=(6.0, 14.0)):
    """Dialogue: words with tiny gaps, and now and then a real pause, which is
    also silent on the stem. Some pauses follow a sentence end."""
    rng = random.Random(seed)
    words, silence, t = [], [], 0.5
    next_pause = t + rng.uniform(*pause_every)
    while t < duration - 1.0:
        length = rng.uniform(0.15, 0.5)
        ends_sentence = t + length >= next_pause and rng.random() < 0.5
        words.append(W(t, t + length, "बोला।" if ends_sentence else "शब्द"))
        t += length
        if t >= next_pause:
            gap = rng.choice([0.6, 0.7, 1.0, 1.4, 2.2])
            silence.append((t + 0.03, t + gap - 0.03))
            t += gap
            next_pause = t + rng.uniform(*pause_every)
        else:
            t += rng.uniform(0.02, 0.12)
    return words, silence


def distance_to_words(time, words):
    """0 inside a word, else the distance to the nearest one."""
    best = float("inf")
    for w in words:
        if w.start <= time <= w.end:
            return 0.0
        best = min(best, abs(time - w.start), abs(time - w.end))
    return best


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_episode_cuts_clear_every_word_and_keep_lengths(seed):
    words, silence = speech(900.0, seed=seed)
    stanzas = episode_stanzas(words, 900.0, silence=silence)
    assert stanzas[0].start == 0.0 and stanzas[-1].end == 900.0
    for a, b in zip(stanzas, stanzas[1:]):
        assert a.end == b.start
    for s in stanzas[:-1]:
        assert EPISODE_MIN_SECONDS - 1e-6 <= s.end - s.start <= EPISODE_MAX_SECONDS + 1e-6
        assert s.boundary != "forced"
        assert distance_to_words(s.end, words) >= CUT_WORD_CLEARANCE - 1e-6, s


def talk(duration, gaps, sentence_ends=()):
    """Words of 0.4 s every 0.5 s, none touching the given (start, end) gaps.
    The word before a gap in `sentence_ends` ends a sentence ("।")."""
    words = [W(t / 10, t / 10 + 0.4) for t in range(0, int(duration * 10), 5)
             if not any(a - 0.4 < t / 10 < b for a, b in gaps)]
    for a, _b in sentence_ends:
        last = max((w for w in words if w.end <= a), key=lambda w: w.end)
        words[words.index(last)] = W(last.start, last.end, "गया।")
    return words


def test_a_sentence_end_pause_beats_a_nearer_mid_sentence_pause():
    # the ideal cut is at 47 s: a mid-sentence pause right there, a sentence end 3 s later
    gaps = [(46.5, 47.5), (49.5, 50.5)]
    words = talk(100.0, gaps, sentence_ends=[(49.5, 50.5)])
    stanzas = episode_stanzas(words, 100.0, silence=gaps)
    assert stanzas[0].boundary == "sentence"
    assert stanzas[0].end == pytest.approx(50.0)


def test_a_long_pause_beats_a_short_one_even_further_from_the_target():
    gaps = [(46.7, 47.3), (54.0, 55.5)]
    stanzas = episode_stanzas(talk(100.0, gaps), 100.0, silence=gaps)
    assert stanzas[0].boundary == "pause"
    assert stanzas[0].end == pytest.approx(54.75)


def test_no_pause_in_range_forces_a_cut_in_the_widest_word_gap():
    # continuous speech, no silence on the stem; the widest gap is 50.0-50.3
    words, t = [], 0.0
    while t < 120.0:
        gap = 0.3 if abs(t - 50.0) < 0.2 else 0.08
        words.append(W(t, t + 0.4))
        t += 0.4 + gap
    stanzas = episode_stanzas(words, 120.0, silence=[])
    cut = stanzas[0]
    assert cut.boundary == "forced"
    assert distance_to_words(cut.end, words) > 0           # never inside a word
    widest = max(word_gaps(words, 120.0)[1:-1], key=lambda g: g.end - g.start)
    assert widest.start <= cut.end <= widest.end


def test_a_pause_whisper_puts_a_word_across_is_not_a_cut():
    # the stem is quiet 46.5-47.5, but Whisper places a word over 47.0-47.3
    gaps = [(46.5, 47.5), (52.0, 53.0)]
    words = talk(100.0, gaps) + [W(47.0, 47.3)]
    stanzas = episode_stanzas(words, 100.0, silence=gaps)
    assert stanzas[0].end == pytest.approx(52.5)


def test_fades_fit_inside_the_pause():
    words, silence = speech(400.0, seed=11)
    found = pauses(word_gaps(words, 400.0), silence)
    for s in episode_stanzas(words, 400.0, silence=silence)[:-1]:
        pause = next(p for p in found if p.start <= s.end <= p.end)
        assert s.fade_out is not None and s.fade_out <= MAX_FADE_SECONDS
        assert s.fade_out <= min(s.end - pause.start, pause.end - s.end) + 1e-6


def test_coverage_mode_follows_the_same_rules():
    words, silence = speech(300.0, seed=3)
    stanzas = full_coverage_stanzas(words, 300.0, 58.0, silence=silence)
    for s in stanzas[:-1]:
        assert s.end - s.start <= 58.0 + 1e-6
        assert s.boundary != "forced"
        assert distance_to_words(s.end, words) >= CUT_WORD_CLEARANCE - 1e-6


def test_without_vocal_data_cuts_land_between_words():
    words, _silence = speech(300.0, seed=5)
    for s in episode_stanzas(words, 300.0, silence=None)[:-1]:
        assert distance_to_words(s.end, words) >= CUT_WORD_CLEARANCE - 1e-6


@pytest.mark.parametrize("case", ["49.48", "147.35", "195.67", "242.8", "390.15"])
def test_char_dost_cuts_that_landed_in_speech_now_clear_the_words(case):
    """The baseline cut each of these in or against speech (2026-11-27,
    shorts_eval/char_dost). Words and silence are from that episode."""
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))[case]
    words = [W(a, b, t) for a, b, t in data["words"]]
    silence = [tuple(x) for x in data["silence"]]
    old = float(case)
    gaps = word_gaps(words, old + 12.0)
    cut = choose_cut(gaps, pauses(gaps, silence), [], old,
                     [(old - 5.5, old + 5.5), (old - 10.0, old + 10.0)])
    if cut.kind != "forced":
        assert distance_to_words(cut.time, words) >= CUT_WORD_CLEARANCE - 1e-6, cut
        assert any(a <= cut.time <= b for a, b in silence), cut
    else:
        assert distance_to_words(cut.time, words) > 0, cut


def test_an_earlier_cut_moves_so_a_later_one_lands_in_a_pause():
    # Cutting at 47 (nearest the target) leaves the pause at 108 out of reach
    # (more than 58 s on) and forces a cut in speech; cutting at 52 doesn't.
    gaps = [(46.5, 47.5), (51.5, 52.5), (107.5, 108.5)]
    stanzas = episode_stanzas(talk(150.0, gaps), 150.0, silence=gaps)
    assert [s.boundary for s in stanzas] == ["pause", "pause", "end"]
    assert [s.end for s in stanzas[:-1]] == [52.0, 108.0]

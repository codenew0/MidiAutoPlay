# midi_analyzer.py - MIDIファイルの解析ロジック

import os
from bisect import bisect_left

import mido

from src.constants import (
    KEYBOARD_MIN_NOTE, KEYBOARD_MAX_NOTE,
    BASE_NOTE_TO_KEY, NOTE_NAMES, INSTRUMENT_NAMES,
)


def midi_to_note_name(midi_number: int) -> str:
    """MIDI番号を音名に変換（例: 60 -> 'C4'）"""
    octave = (midi_number // 12) - 1
    note = NOTE_NAMES[midi_number % 12]
    return f"{note}{octave}"


def build_tempo_map(mid: mido.MidiFile) -> list[tuple[int, int]]:
    """
    全トラックからテンポ変化を収集してテンポマップを返す。
    返り値: [(累積tick, tempo), ...] (tick昇順ソート済み)
    デフォルトテンポ (500000 μs/beat = 120 BPM) が先頭に含まれる。
    """
    changes: list[tuple[int, int]] = []
    for track in mid.tracks:
        current_tick = 0
        for msg in track:
            current_tick += msg.time
            if msg.type == 'set_tempo':
                changes.append((current_tick, msg.tempo))

    changes.sort(key=lambda x: x[0])

    # MIDI の既定テンポは 120 BPM。同じ tick に複数の指定がある場合は
    # 後から収集した指定を採用する。
    merged: dict[int, int] = {0: 500000}
    for tick, tempo in changes:
        merged[tick] = tempo
    return sorted(merged.items())


class TickConverter:
    """tick を秒数に変換する。テンポ変化点までの累積秒を事前計算しておく。"""

    def __init__(self, tempo_map: list[tuple[int, int]], ticks_per_beat: int):
        self._ticks_per_beat = ticks_per_beat
        self._ticks = [tick for tick, _ in tempo_map]
        self._tempos = [tempo for _, tempo in tempo_map]
        self._seconds = [0.0]
        for i in range(1, len(tempo_map)):
            self._seconds.append(self._seconds[-1] + mido.tick2second(
                self._ticks[i] - self._ticks[i - 1], ticks_per_beat, self._tempos[i - 1]
            ))

    def to_seconds(self, tick: int) -> float:
        i = max(0, bisect_left(self._ticks, tick) - 1)
        return self._seconds[i] + mido.tick2second(
            tick - self._ticks[i], self._ticks_per_beat, self._tempos[i]
        )


def load_midi_file(filepath: str) -> tuple[dict, list[dict]]:
    """
    MIDIファイルを1回だけ読み込み、基本情報と再生用イベントを返す。
    返り値: (info, events)
      info   : filename, format, track_count, ticks_per_beat,
               total_time, bpm, bpm_changes, tracks
      events : [{'time': float, 'type': 'press'|'release', 'note': int, 'track': int}, ...]
               （時刻順。同時刻のイベントはファイル内の順序を保つ）
    """
    mid = mido.MidiFile(filepath, clip=True)
    tempo_map = build_tempo_map(mid)
    converter = TickConverter(tempo_map, mid.ticks_per_beat)

    tracks: list[dict] = []
    events: list[dict] = []
    for track_num, track in enumerate(mid.tracks):
        name = ''
        instruments: set[str] = set()
        note_count = 0
        current_tick = 0

        for msg in track:
            current_tick += msg.time
            if msg.type in ('note_on', 'note_off'):
                is_press = msg.type == 'note_on' and msg.velocity > 0
                note_count += is_press
                events.append({
                    'time': converter.to_seconds(current_tick),
                    'type': 'press' if is_press else 'release',
                    'note': msg.note,
                    'track': track_num,
                })
            elif msg.type == 'track_name':
                name = msg.name
            elif msg.type == 'program_change':
                instruments.add(
                    INSTRUMENT_NAMES.get(msg.program + 1, f"Program {msg.program + 1}")
                )

        tracks.append({
            'track_number': track_num,
            'name': name,
            'instruments': sorted(instruments),
            'note_count': note_count,
            'duration': converter.to_seconds(current_tick),
        })

    events.sort(key=lambda event: event['time'])
    total_time = max((track['duration'] for track in tracks), default=0.0)

    # 時間加重平均BPM（最後のテンポは曲の終わりまで続く）
    if total_time > 0:
        starts = [min(converter.to_seconds(tick), total_time) for tick, _ in tempo_map]
        ends = [*starts[1:], total_time]
        average_bpm = sum(
            mido.tempo2bpm(tempo) * (end - start)
            for (_, tempo), start, end in zip(tempo_map, starts, ends)
        ) / total_time
    else:
        average_bpm = mido.tempo2bpm(tempo_map[0][1])

    info = {
        'filename': os.path.basename(filepath),
        'format': mid.type,
        'track_count': len(mid.tracks),
        'ticks_per_beat': mid.ticks_per_beat,
        'total_time': total_time,
        'bpm': round(average_bpm, 2),
        'bpm_changes': len(tempo_map) - 1,
        'tracks': tracks,
    }
    return info, events


def analyze_midi_range(
    events: list[dict],
    keyboard_min_note: int = KEYBOARD_MIN_NOTE,
    keyboard_max_note: int = KEYBOARD_MAX_NOTE,
) -> tuple[int, list[str]]:
    """
    再生イベントの音域を分析して最適なオクターブシフト量を計算する。
    返り値: (shift_semitones, log_messages)
    """
    logs: list[str] = []
    all_notes = [event['note'] for event in events if event['type'] == 'press']

    if not all_notes:
        return 0, logs

    min_note = min(all_notes)
    max_note = max(all_notes)
    midi_range = max_note - min_note
    keyboard_range = keyboard_max_note - keyboard_min_note

    logs.append(
        f"音域分析: 元の範囲 {midi_to_note_name(min_note)}-{midi_to_note_name(max_note)} "
        f"(幅: {midi_range}半音)"
    )

    midi_center = (min_note + max_note) / 2
    keyboard_center = (keyboard_min_note + keyboard_max_note) / 2
    shift = round((keyboard_center - midi_center) / 12) * 12

    if midi_range > keyboard_range:
        logs.append(
            f"警告: 曲の音域({midi_range}半音)が演奏範囲({keyboard_range}半音)を超えています"
        )
    else:
        shifted_min = min_note + shift
        shifted_max = max_note + shift
        if shifted_min < keyboard_min_note:
            additional = keyboard_min_note - shifted_min
            shift += (additional // 12 + (1 if additional % 12 > 0 else 0)) * 12
        elif shifted_max > keyboard_max_note:
            additional = shifted_max - keyboard_max_note
            shift -= (additional // 12 + (1 if additional % 12 > 0 else 0)) * 12

    final_min = min_note + shift
    final_max = max_note + shift

    logs.append(f"オクターブシフト: {shift // 12:+d}オクターブ ({shift:+d}半音)")
    logs.append(f"シフト後の範囲: {midi_to_note_name(final_min)}-{midi_to_note_name(final_max)}")

    out_low = max(0, keyboard_min_note - final_min)
    out_high = max(0, final_max - keyboard_max_note)
    if out_low > 0:
        logs.append(f"警告: {out_low}半音が低音側で範囲外です")
    if out_high > 0:
        logs.append(f"警告: {out_high}半音が高音側で範囲外です")

    return shift, logs


def apply_octave_shift(
    shift: int, base_mapping: dict | None = None
) -> tuple[dict, list[str]]:
    """
    オクターブシフトを適用した新しいノート→キーのマッピングを返す。
    返り値: (note_to_key, log_messages)
    """
    note_to_key: dict = {}
    logs: list[str] = []

    mapping = BASE_NOTE_TO_KEY if base_mapping is None else base_mapping
    for original_note, key in mapping.items():
        shifted_note = original_note - shift
        if 0 <= shifted_note <= 127:
            note_to_key[shifted_note] = key

    if note_to_key:
        mapped_notes = sorted(note_to_key.keys())
        logs.append(
            f"マッピング範囲: {midi_to_note_name(mapped_notes[0])}-"
            f"{midi_to_note_name(mapped_notes[-1])} ({len(mapped_notes)}キー)"
        )

    return note_to_key, logs

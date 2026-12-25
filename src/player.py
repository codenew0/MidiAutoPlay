# player.py - MIDIキー再生エンジン（バックグラウンドスレッド処理）

import time
import threading
from bisect import bisect_left
from pynput.keyboard import Controller, Key, KeyCode

from src.constants import FULL_POWER_NOTE_TO_KEY
from src.midi_analyzer import midi_to_note_name


class MidiPlayer:
    """
    MIDIイベントをキーボード入力として送出するエンジン。
    UI から独立しており、コールバック経由で状態を通知する。
    """

    def __init__(self):
        self.keyboard = Controller()
        self.is_playing = False
        self.play_thread: threading.Thread | None = None

        # 再生位置（秒、等速換算）。ミュート変更でイベント数が変わっても
        # ずれないよう、インデックスではなく時刻で保持する。
        # 再生中は再生スレッドが、停止中は UI 側が更新する。
        self.position: float = 0.0

        # コールバック（UI 側でセットする）
        self.on_status_update = None    # fn(message: str)
        self.on_progress_update = None  # fn(percent: float)
        self.on_playback_finished = None  # fn()
        self.on_error = None            # fn(message: str)

    # ------------------------------------------------------------------
    # 公開API
    # ------------------------------------------------------------------

    def start(self, events: list[dict], note_to_key: dict,
              muted_tracks: set, speed: float) -> bool:
        """現在位置から再生を開始する（別スレッドで実行）。開始できたら True"""
        if self._is_thread_alive():
            return False

        duration = events[-1]['time'] if events else 0.0
        audible = [event for event in events if event['track'] not in muted_tracks]
        self.is_playing = True
        self.play_thread = threading.Thread(
            target=self._play_events,
            args=(audible, note_to_key, speed, duration),
            daemon=True,
        )
        self.play_thread.start()
        return True

    def stop_and_release(self, timeout: float = 1.0) -> bool:
        """
        再生スレッドを停止し、その終了後に全キーを確実に解放する。
        再生位置は維持される。スレッドが終了していれば True
        """
        self.is_playing = False
        if self._is_thread_alive():
            self.play_thread.join(timeout=timeout)

        # 停止要求直前に再生スレッドがキーを押す競合を防ぐため、join 後に
        # 改めて全キーを解放する。
        self._release_all_keys()
        return not self._is_thread_alive()

    # ------------------------------------------------------------------
    # 内部処理
    # ------------------------------------------------------------------

    def _is_thread_alive(self) -> bool:
        return self.play_thread is not None and self.play_thread.is_alive()

    def _release_all_keys(self) -> None:
        for key in _ALL_KEYS:
            self._release_quietly(key)

    def _release_quietly(self, key) -> None:
        try:
            self.keyboard.release(key)
        except Exception:
            pass

    def _emit_status(self, msg: str) -> None:
        if self.on_status_update:
            self.on_status_update(msg)

    def _emit_progress(self, percent: float) -> None:
        if self.on_progress_update:
            self.on_progress_update(percent)

    def _play_events(self, events: list[dict], note_to_key: dict,
                     speed: float, duration: float) -> None:
        """バックグラウンドスレッドで実行される再生ループ"""
        # 押下中の物理キー -> (押しているキー定義, 重なっている音の数)
        currently_pressed: dict[object, tuple[object, int]] = {}

        try:
            start_index = bisect_left(events, self.position, key=lambda e: e['time'])
            play_start = time.perf_counter() - self.position / speed

            for i in range(start_index, len(events)):
                event = events[i]
                target_time = event['time'] / speed
                while self.is_playing:
                    wait = target_time - (time.perf_counter() - play_start)
                    if wait <= 0:
                        break
                    time.sleep(min(wait, 0.01))

                self.position = event['time']
                if not self.is_playing:
                    return

                shortcut = note_to_key.get(event['note'])
                if shortcut is None:
                    continue

                action = self._send_key(event['type'], shortcut, currently_pressed)

                pressed_display = ' + '.join(
                    sorted(str(key) for key in currently_pressed)
                ) or 'なし'
                self._emit_status(
                    f"{event['time']:.3f}s | {action} {shortcut}"
                    f"({midi_to_note_name(event['note'])}) "
                    f"[Track{event['track']}] | 現在押下: {pressed_display}"
                )
                if duration > 0:
                    self._emit_progress(event['time'] / duration * 100)

            # 最後まで再生した場合は先頭に戻して通知
            if self.is_playing:
                self.position = 0.0
                if self.on_playback_finished:
                    self.on_playback_finished()

        except Exception as e:
            if self.on_error:
                self.on_error(f"再生中にエラーが発生しました: {e}")
        finally:
            for key in currently_pressed:
                self._release_quietly(key)

    @staticmethod
    def _key_parts(shortcut) -> tuple:
        """キー定義を (修飾キー or None, 通常キー) に変換する"""
        if not isinstance(shortcut, tuple):
            return None, shortcut
        kind, value = shortcut
        if kind == 'ctrl':
            return Key.ctrl, MidiPlayer._key_parts(value)[1]
        if kind == 'vk_ext':
            return None, KeyCode.from_vk(value, _flags=1)
        return None, KeyCode.from_vk(value)

    def _send_key(self, event_type: str, shortcut,
                  currently_pressed: dict[object, tuple[object, int]]) -> str:
        """キーを送信して現在の押下状態を更新。アクション名を返す。"""
        modifier, key = self._key_parts(shortcut)
        owner, count = currently_pressed.get(key, (None, 0))

        if event_type == 'press':
            if owner == shortcut:
                currently_pressed[key] = (shortcut, count + 1)
                return "PRESS"
            # フルパワーモードの低音と高音は、Ctrl の有無だけが違う同じ
            # 物理キーを使う。もう一方が押下中なら離してから押し直す。
            if owner is not None:
                self.keyboard.release(key)
                del currently_pressed[key]
            # 修飾キーはショートカットの keydown を発生させる瞬間だけ
            # 押す。音の長さだけ保持すると、同時に鳴る通常キーまで
            # Ctrl付きとして送られてしまう。
            if modifier is not None:
                self.keyboard.press(modifier)
            try:
                self.keyboard.press(key)
            finally:
                if modifier is not None:
                    self.keyboard.release(modifier)
            currently_pressed[key] = (shortcut, 1)
            return "PRESS"

        # release（もう一方の音にキーを譲った後の release は無視する）
        if owner != shortcut:
            return "ALREADY RELEASED"
        if count > 1:
            currently_pressed[key] = (shortcut, count - 1)
            return "STILL PRESSED"
        self.keyboard.release(key)
        del currently_pressed[key]
        return "RELEASE"


# 停止時に解放する全キー（FFXIVモードのキーはフルパワーモードに含まれる）
_ALL_KEYS = list(dict.fromkeys([
    *(MidiPlayer._key_parts(shortcut)[1] for shortcut in FULL_POWER_NOTE_TO_KEY.values()),
    Key.ctrl,
]))

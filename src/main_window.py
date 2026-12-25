# main_window.py - メインウィンドウのUI定義と制御ロジック

import os
import queue
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
from pynput.keyboard import GlobalHotKeys

from src.constants import BASE_NOTE_TO_KEY, PLAY_MODES
from src.midi_analyzer import (
    analyze_midi_range, apply_octave_shift, load_midi_file, midi_to_note_name,
)
from src.player import MidiPlayer
from src.playlist_manager import PlaylistManager
from src.overlay_window import OverlayWindow, _draw_progress

MAX_LOG_LINES = 1000


class MidiPlayerUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("MIDI to Keys Player")

        # ウィンドウを画面中央に配置
        w, h = 650, 880
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")
        self.root.configure(bg='#f0f0f0')

        # 状態変数
        self.midi_file: str | None = None
        self.midi_info: dict | None = None
        self.events: list[dict] = []      # 選択中の曲の全イベント
        self.key_event_count: int = 0     # うち現在のマッピングで演奏できる音符数
        self.note_to_key: dict = BASE_NOTE_TO_KEY.copy()
        self.play_mode = tk.StringVar(value='ffxiv')
        self.muted_tracks: set = set()
        self.current_shift: int = 0
        self._speed_was_playing = False
        self._player_events: queue.Queue[tuple[str, object]] = queue.Queue()

        # サブコンポーネント
        self.player = MidiPlayer()
        self.playlist_mgr = PlaylistManager()

        # プレイヤーのコールバックを登録
        self.player.on_status_update = lambda msg: self._player_events.put(('status', msg))
        self.player.on_progress_update = lambda pct: self._player_events.put(('progress', pct))
        self.player.on_playback_finished = lambda: self._player_events.put(('finished', None))
        self.player.on_error = lambda msg: self._player_events.put(('error', msg))

        # オーバーレイ
        self.overlay = OverlayWindow(
            root=self.root,
            on_toggle_play=self.toggle_play,
            on_previous=self.play_previous,
            on_next=self.play_next,
            on_close=self.close_overlay,
            on_progress_click=self.on_progress_click,
            on_speed_change=self._on_overlay_speed_change,
            on_speed_drag_start=self._on_overlay_speed_drag_start,
        )

        # グローバルホットキー
        self.hotkeys = GlobalHotKeys({
            '<ctrl>+<alt>+p': lambda: self.root.after(0, self.toggle_play),
            '<ctrl>+<alt>+s': lambda: self.root.after(0, self.reset_play),
            '<ctrl>+<alt>+<right>': lambda: self.root.after(0, self.play_next),
            '<ctrl>+<alt>+<left>': lambda: self.root.after(0, self.play_previous),
        })
        self.hotkeys.start()

        self.create_widgets()
        self.root.after(20, self._process_player_events)

    def _process_player_events(self) -> None:
        """再生スレッドからの通知をTkのメインスレッドで処理する。"""
        messages: list[str] = []
        progress = None
        end_event = None
        try:
            # 描画を減らすため、溜まった通知はまとめて1回で反映する
            while end_event is None:
                event_type, value = self._player_events.get_nowait()
                if event_type == 'status':
                    messages.append(value)
                elif event_type == 'progress':
                    progress = value
                else:
                    end_event = (event_type, value)
        except queue.Empty:
            pass

        try:
            if messages:
                self.log(*messages)
            if progress is not None:
                self._set_progress(progress)
            if end_event is not None:
                if end_event[0] == 'finished':
                    self.on_playback_finished()
                else:
                    self._on_player_error(end_event[1])
        finally:
            self.root.after(20, self._process_player_events)

    # ------------------------------------------------------------------
    # UI構築
    # ------------------------------------------------------------------

    def create_widgets(self) -> None:
        main_frame = ttk.Frame(self.root, padding="10")
        main_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # ファイル/フォルダ選択
        file_frame = ttk.LabelFrame(main_frame, text="ファイル/フォルダ選択", padding="10")
        file_frame.grid(row=0, column=0, columnspan=2, sticky=(tk.W, tk.E), pady=(0, 10))

        self.file_path_var = tk.StringVar()
        ttk.Entry(file_frame, textvariable=self.file_path_var,
                  width=50, state='readonly').grid(row=0, column=0, padx=(0, 5))
        ttk.Button(file_frame, text="ファイル選択",
                   command=self.browse_file).grid(row=0, column=1, padx=(0, 5))
        ttk.Button(file_frame, text="フォルダ選択",
                   command=self.browse_folder).grid(row=0, column=2, padx=(0, 5))

        # 演奏モード
        mode_frame = ttk.LabelFrame(main_frame, text="演奏モード", padding="10")
        mode_frame.grid(row=1, column=0, columnspan=2, sticky=(tk.W, tk.E), pady=(0, 10))
        ttk.Radiobutton(
            mode_frame, text="FFXIVモード (C3-C6 / 37キー)",
            variable=self.play_mode, value='ffxiv', command=self.on_mode_change,
        ).grid(row=0, column=0, sticky=tk.W, padx=(0, 20))
        ttk.Radiobutton(
            mode_frame, text="フルパワーモード (A0-C8 / 88キー)",
            variable=self.play_mode, value='full', command=self.on_mode_change,
        ).grid(row=0, column=1, sticky=tk.W)

        # 音域設定
        tr_frame = ttk.LabelFrame(main_frame, text="音域設定", padding="10")
        tr_frame.grid(row=2, column=0, columnspan=2, sticky=(tk.W, tk.E), pady=(0, 10))

        self.auto_transpose = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            tr_frame, text="選択モードの音域に自動調整",
            variable=self.auto_transpose, command=self.on_transpose_toggle,
        ).grid(row=0, column=0, sticky=tk.W, padx=(0, 20))

        self.transpose_status_label = ttk.Label(tr_frame, text="シフト: なし", foreground='blue')
        self.transpose_status_label.grid(row=0, column=1, sticky=tk.W)

        manual_frame = ttk.Frame(tr_frame)
        manual_frame.grid(row=1, column=0, columnspan=2, sticky=tk.W, pady=(5, 0))
        ttk.Label(manual_frame, text="手動調整:").grid(row=0, column=0, padx=(0, 5))
        ttk.Button(manual_frame, text="▼ -1オクターブ",
                   command=lambda: self.manual_shift(-12), width=15).grid(row=0, column=1, padx=(0, 5))
        ttk.Button(manual_frame, text="リセット",
                   command=self.reset_shift, width=10).grid(row=0, column=2, padx=(0, 5))
        ttk.Button(manual_frame, text="▲ +1オクターブ",
                   command=lambda: self.manual_shift(12), width=15).grid(row=0, column=3)

        # プレイリスト
        pl_frame = ttk.LabelFrame(main_frame, text="プレイリスト", padding="10")
        pl_frame.grid(row=3, column=0, columnspan=2,
                      sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 10))

        self.playlist_tree = ttk.Treeview(pl_frame, columns=('status',), height=6)
        self.playlist_tree.heading('#0', text='ファイル名')
        self.playlist_tree.heading('status', text='状態')
        self.playlist_tree.column('#0', width=400)
        self.playlist_tree.column('status', width=50)
        self.playlist_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        pl_sb = ttk.Scrollbar(pl_frame, orient=tk.VERTICAL, command=self.playlist_tree.yview)
        pl_sb.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self.playlist_tree.configure(yscrollcommand=pl_sb.set)
        self.playlist_tree.bind('<Double-1>', self.on_playlist_double_click)

        pl_ctrl = ttk.Frame(pl_frame)
        pl_ctrl.grid(row=1, column=0, columnspan=2, sticky=(tk.W, tk.E), pady=(10, 0))
        self.prev_btn = ttk.Button(pl_ctrl, text="◀ 前の曲",
                                   command=self.play_previous, state='disabled')
        self.prev_btn.grid(row=0, column=0, padx=(0, 5))
        self.next_btn = ttk.Button(pl_ctrl, text="次の曲 ▶",
                                   command=self.play_next, state='disabled')
        self.next_btn.grid(row=0, column=1, padx=(0, 5))
        self.shuffle_btn = ttk.Button(pl_ctrl, text="🔀 シャッフル",
                                      command=self.shuffle_playlist, state='disabled')
        self.shuffle_btn.grid(row=0, column=2, padx=(0, 5))

        # MIDI情報
        info_frame = ttk.LabelFrame(main_frame, text="MIDI情報", padding="10")
        info_frame.grid(row=4, column=0, columnspan=2,
                        sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 10))

        self.info_text = scrolledtext.ScrolledText(info_frame, height=6, width=80, wrap=tk.WORD)
        self.info_text.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        track_frame = ttk.LabelFrame(
            info_frame, text="トラック詳細 (ダブルクリックでミュート切り替え)"
        )
        track_frame.grid(row=1, column=0, sticky=(tk.W, tk.E, tk.N, tk.S), pady=(10, 0))

        self.track_tree = ttk.Treeview(
            track_frame, columns=('name', 'instrument', 'notes', 'duration', 'muted'), height=6
        )
        for col, text, width in [
            ('#0', 'トラック', 80), ('name', '名前', 80), ('instrument', '楽器', 100),
            ('notes', '音符数', 80), ('duration', '長さ(秒)', 80), ('muted', 'ミュート', 80),
        ]:
            self.track_tree.heading(col, text=text)
            self.track_tree.column(col, width=width)

        self.track_tree.bind('<Double-1>', self.on_track_double_click)
        self.track_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        tr_sb = ttk.Scrollbar(track_frame, orient=tk.VERTICAL, command=self.track_tree.yview)
        tr_sb.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self.track_tree.configure(yscrollcommand=tr_sb.set)

        # 再生コントロール
        ctrl_frame = ttk.LabelFrame(
            main_frame,
            text="再生コントロール (Ctrl+Alt+P=再生/停止, Ctrl+Alt+S=リセット, Ctrl+Alt+←/→=前/次)",
            padding="10",
        )
        ctrl_frame.grid(row=5, column=0, columnspan=2, sticky=(tk.W, tk.E), pady=(0, 10))

        self.play_btn = ttk.Button(ctrl_frame, text="▶ PLAY",
                                   command=self.toggle_play, state='disabled')
        self.play_btn.grid(row=0, column=0, padx=(0, 10))
        self.reset_btn = ttk.Button(ctrl_frame, text="↺ RESET",
                                    command=self.reset_play, state='disabled')
        self.reset_btn.grid(row=0, column=1, padx=(0, 10))

        ttk.Label(ctrl_frame, text="速度:").grid(row=0, column=2, padx=(20, 5))
        self.speed_var = tk.DoubleVar(value=1.0)
        ttk.Scale(ctrl_frame, from_=0.1, to=2.0, variable=self.speed_var,
                  orient=tk.HORIZONTAL, length=200).grid(row=0, column=3, padx=(0, 10))
        self.speed_label = ttk.Label(ctrl_frame, text="1.0x")
        self.speed_label.grid(row=0, column=4)
        self.speed_var.trace_add('write', self._update_speed_label)

        self.progress_var = tk.DoubleVar()
        self.progress_bar = tk.Canvas(
            ctrl_frame, height=20, bg='#e0e0e0', highlightthickness=0, cursor='hand2'
        )
        self.progress_bar.grid(row=1, column=0, columnspan=5,
                                sticky=(tk.W, tk.E), pady=(10, 0))
        self.progress_bar.bind('<Button-1>', self.on_progress_click)
        self.progress_bar.bind(
            '<Configure>', lambda e: _draw_progress(self.progress_bar, self.progress_var)
        )
        self.progress_var.trace_add(
            'write', lambda *a: _draw_progress(self.progress_bar, self.progress_var)
        )

        # ステータスログ
        status_frame = ttk.Frame(main_frame)
        status_frame.grid(row=6, column=0, columnspan=2, sticky=(tk.W, tk.E))
        self.status_text = scrolledtext.ScrolledText(
            status_frame, height=8, width=80, wrap=tk.WORD
        )
        self.status_text.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))

        # グリッドの重み設定
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main_frame.columnconfigure(0, weight=1)
        # 演奏モード追加後の行番号。固定操作欄（音域設定など）は縮めず、
        # 内容量の多いプレイリストとMIDI情報だけを可変高さにする。
        for row in (3, 4):
            main_frame.rowconfigure(row, weight=1)
        info_frame.columnconfigure(0, weight=1)
        info_frame.rowconfigure(1, weight=1)
        track_frame.columnconfigure(0, weight=1)
        track_frame.rowconfigure(0, weight=1)
        ctrl_frame.columnconfigure(3, weight=1)
        status_frame.columnconfigure(0, weight=1)
        status_frame.rowconfigure(0, weight=1)
        pl_frame.columnconfigure(0, weight=1)
        pl_frame.rowconfigure(0, weight=1)

    # ------------------------------------------------------------------
    # ファイル/フォルダ選択
    # ------------------------------------------------------------------

    def browse_file(self) -> None:
        path = filedialog.askopenfilename(
            title="MIDIファイルを選択",
            filetypes=[("MIDI files", "*.mid *.midi"), ("All files", "*.*")],
        )
        if not path:
            return
        if not self._stop_player():
            return
        self.playlist_mgr.set_single_file(path)
        self._enable_playlist_buttons()
        self._load_current()
        self.log(f"ファイルが選択されました: {os.path.basename(path)}")

    def browse_folder(self) -> None:
        folder = filedialog.askdirectory(title="MIDIファイルが含まれるフォルダを選択")
        if not folder:
            return
        if not self._stop_player():
            return
        count = self.playlist_mgr.load_folder(folder)
        if count == 0:
            self._show_stopped()
            messagebox.showinfo("情報", "選択されたフォルダにMIDIファイルが見つかりませんでした。")
            self.log("選択されたフォルダにMIDIファイルがありませんでした。")
            return

        self._enable_playlist_buttons()
        self._load_current()
        self.log(f"フォルダから{count}個のMIDIファイルが見つかりました: {folder}")

    def _enable_playlist_buttons(self) -> None:
        for button in (self.prev_btn, self.next_btn, self.shuffle_btn):
            button.config(state='normal')

    def _load_current(self, play: bool = False) -> None:
        """プレイリストの現在曲を読み込む。再生スレッドの停止後に呼ぶこと。"""
        self.midi_file = self.playlist_mgr.current_file
        self.file_path_var.set(self.midi_file or '')
        self.overlay.set_filename(os.path.basename(self.midi_file or ''))
        self.analyze_file()
        if play and self.key_event_count:
            self._start()
        else:
            self._show_stopped()

    # ------------------------------------------------------------------
    # MIDI解析
    # ------------------------------------------------------------------

    def _base_mapping(self) -> dict:
        return PLAY_MODES[self.play_mode.get()]

    def on_mode_change(self) -> None:
        """演奏モードを切り替え、選択中のMIDIを新しい範囲に割り当て直す。"""
        was_playing = self.player.is_playing
        if not self._stop_player():
            return
        self.log(f"演奏モードを {self._mode_name()} に変更しました。")
        if self.midi_file:
            self._refresh_shift()
        if was_playing and self.key_event_count:
            self._start()
        else:
            self._show_stopped()

    def _mode_name(self) -> str:
        return 'FFXIVモード' if self.play_mode.get() == 'ffxiv' else 'フルパワーモード'

    def analyze_file(self) -> None:
        """現在の midi_file を解析してUIを更新"""
        if not self.midi_file:
            return

        self._clear_song()
        self.muted_tracks.clear()
        self.player.position = 0.0
        self._set_progress(0)

        try:
            self.log("MIDIファイルを解析中...")
            self.root.update_idletasks()
            self.midi_info, self.events = load_midi_file(self.midi_file)
            self._refresh_shift()
            self._display_track_info()
            self.play_btn.config(state='normal')
            self.log(f"解析完了：{self.key_event_count}個のキーイベントが見つかりました。")

        except Exception as e:
            self._clear_song()
            self.log(f"エラー: {e}")
            messagebox.showerror("エラー", f"ファイル解析中にエラーが発生しました:\n{e}")

    def _clear_song(self) -> None:
        """曲データを消す（解析失敗時に前の曲のデータで再生されるのを防ぐ）"""
        self.events = []
        self.key_event_count = 0
        self.midi_info = None
        self.play_btn.config(state='disabled')
        self.info_text.delete('1.0', tk.END)
        self.track_tree.delete(*self.track_tree.get_children())

    # ------------------------------------------------------------------
    # 音域調整
    # ------------------------------------------------------------------

    def _refresh_shift(self) -> None:
        """自動調整の設定に従ってシフト量を決め直す"""
        if self.auto_transpose.get():
            base_mapping = self._base_mapping()
            shift, logs = analyze_midi_range(
                self.events, min(base_mapping), max(base_mapping)
            )
            self.log(*logs)
        else:
            shift = 0
            self.log("元のメジャーで再生します（シフトなし）")
        self._apply_shift(shift)

    def _apply_shift(self, shift: int) -> None:
        """シフト量をマッピングと表示に反映する（再生中なら次の再生開始から有効）"""
        self.current_shift = shift
        self.note_to_key, logs = apply_octave_shift(shift, self._base_mapping())
        self.log(*logs)
        self.key_event_count = sum(
            event['type'] == 'press' and event['note'] in self.note_to_key
            for event in self.events
        )
        self._display_midi_info()
        self._update_transpose_status()

    def on_transpose_toggle(self) -> None:
        if self.midi_file:
            self.log("音域設定を変更しました。")
            self._refresh_shift()

    def manual_shift(self, semitones: int) -> None:
        if not self.midi_file:
            return
        self.auto_transpose.set(False)
        shift = self.current_shift + semitones
        self.log(f"手動シフト: {shift // 12:+d}オクターブ ({shift:+d}半音)")
        self._apply_shift(shift)
        self.log(f"手動調整完了：{self.key_event_count}個のキーイベント")

    def reset_shift(self) -> None:
        if self.midi_file:
            self.log("シフトをリセットしました")
            self._refresh_shift()

    def _update_transpose_status(self) -> None:
        if self.auto_transpose.get():
            text = f"自動調整: {self.current_shift // 12:+d}オクターブ ({self.current_shift:+d}半音)"
            color = 'blue'
        elif self.current_shift == 0:
            text, color = "元のメジャー", 'green'
        else:
            text = f"手動調整: {self.current_shift // 12:+d}オクターブ ({self.current_shift:+d}半音)"
            color = 'orange'
        self.transpose_status_label.config(text=text, foreground=color)

    # ------------------------------------------------------------------
    # 再生コントロール
    # ------------------------------------------------------------------

    def toggle_play(self) -> None:
        if self.player.is_playing:
            self._pause()
        elif self.key_event_count:
            self._start()
        else:
            messagebox.showwarning("警告", "演奏できるMIDIファイルを読み込んでください。")

    def _stop_player(self) -> bool:
        """再生スレッドを止め、処理待ちの古い通知を破棄する。停止できたら True"""
        if not self.player.stop_and_release():
            self.log("前の再生処理が停止しなかったため、操作を中止しました。")
            self._show_stopped()
            return False
        # 残った進捗や完了通知が、リセット後や次の曲に反映されるのを防ぐ
        while not self._player_events.empty():
            self._player_events.get_nowait()
        return True

    def _show_stopped(self) -> None:
        """停止中の表示に切り替える"""
        self.play_btn.config(text="▶ PLAY")
        self.overlay.set_play_button_text("▶ 再生")
        self.update_playlist_display()

    def _set_progress(self, percent: float) -> None:
        self.progress_var.set(percent)
        self.overlay.set_progress(percent)

    def _start(self) -> None:
        position = self.player.position
        speed = self._speed()
        if not self.player.start(self.events, self.note_to_key, self.muted_tracks, speed):
            return
        self.play_btn.config(text="⏸ PAUSE")
        self.reset_btn.config(state='normal')

        filename = os.path.basename(self.midi_file or "")
        if self.overlay.is_open():
            self.overlay.set_filename(filename)
            self.overlay.set_play_button_text("⏸ 停止")
        else:
            self.overlay.create(filename, speed=speed)
            self.overlay.set_progress(self.progress_var.get())

        self.update_playlist_display()

        if self.root.state() == 'normal':
            self.root.withdraw()
            self.root.after(100, self.root.iconify)

        self.log(
            "再生を開始しました。" if position == 0
            else f"再生を再開しました。(位置: {position:.1f}秒)"
        )

    def _pause(self) -> None:
        if not self._stop_player():
            return
        self._show_stopped()
        self.log(f"再生を一時停止しました。(位置: {self.player.position:.1f}秒)")

    def reset_play(self) -> None:
        if not self._stop_player():
            return
        self._speed_was_playing = False
        self.player.position = 0.0
        self._set_progress(0)
        self._show_stopped()
        self.log("再生位置をリセットしました。")

    def _on_player_error(self, msg: str) -> None:
        self.log(msg)
        self._stop_player()
        self.player.position = 0.0
        self.reset_btn.config(state='disabled')
        self._set_progress(0)
        if self.root.state() != 'normal':
            self.root.deiconify()
        self.overlay.destroy()
        self._show_stopped()
        self.log("再生を停止しました。")

    # ------------------------------------------------------------------
    # プレイリスト操作
    # ------------------------------------------------------------------

    def on_playlist_double_click(self, event) -> None:
        """プレイリストのダブルクリックで曲を選択（再生中なら停止してから切り替え）"""
        item = self.playlist_tree.identify_row(event.y)
        if not item:
            return
        clicked_index = self.playlist_tree.index(item)
        if clicked_index == self.playlist_mgr.current_index:
            return  # 既に選択中

        if not self._stop_player():
            return
        self.playlist_mgr.current_index = clicked_index
        self._load_current()
        self.log(f"選択: {os.path.basename(self.midi_file or '')}")

    def shuffle_playlist(self) -> None:
        """プレイリストをシャッフルする（再生中なら新しい先頭の曲から再生を続ける）"""
        if not self.playlist_mgr.is_multi():
            return
        was_playing = self.player.is_playing
        if not self._stop_player():
            return
        self.playlist_mgr.shuffle()
        self._load_current(play=was_playing)
        self.log("プレイリストをシャッフルしました。")

    def play_next(self, auto_play: bool = False) -> None:
        self._move_song(self.playlist_mgr.go_next, "次の曲", auto_play)

    def play_previous(self) -> None:
        self._move_song(self.playlist_mgr.go_previous, "前の曲")

    def _move_song(self, move, label: str, auto_play: bool = False) -> None:
        if not self.playlist_mgr.playlist:
            return
        was_playing = self.player.is_playing or auto_play
        # 旧スレッドの停止後に解放することで、停止処理中に押されたキーも
        # 次の曲へ持ち越さない。
        if not self._stop_player():
            return
        self.log(f"{label}: {os.path.basename(move())}")
        self._load_current(play=was_playing)

    def on_playback_finished(self) -> None:
        """再生完了時のコールバック"""
        if self.playlist_mgr.is_multi():
            self.log("曲が終了しました。次の曲を再生します。")
            self.play_next(auto_play=True)
        elif self._stop_player():
            self._set_progress(100)
            self._show_stopped()
            self.log("再生が完了しました。")

    # ------------------------------------------------------------------
    # シーク
    # ------------------------------------------------------------------

    def on_progress_click(self, event) -> None:
        bar_width = event.widget.winfo_width()
        if not self.key_event_count or bar_width <= 0:
            return
        percent = max(0.0, min(100.0, event.x / bar_width * 100))
        # 進捗表示と同じ基準（最後のイベント時刻）で位置を求める
        target_time = percent / 100 * self.events[-1]['time']

        was_playing = self.player.is_playing
        if not self._stop_player():
            return
        self.player.position = target_time
        self._set_progress(percent)
        self.log(f"シーク: {target_time:.1f}秒 ({percent:.0f}%)")
        if was_playing:
            self._start()

    # ------------------------------------------------------------------
    # オーバーレイ
    # ------------------------------------------------------------------

    def close_overlay(self) -> None:
        if self.player.is_playing:
            self._pause()
        if self.root.state() != 'normal':
            self.root.deiconify()
        self.overlay.destroy()
        self.update_playlist_display()
        self.log("プレイウィンドウを閉じました。進度は維持されています。")

    def _on_overlay_speed_drag_start(self) -> None:
        """速度スライダーのドラッグ開始時に再生を停止"""
        self._speed_was_playing = self.player.is_playing
        if self._speed_was_playing and self._stop_player():
            self._show_stopped()

    def _on_overlay_speed_change(self, speed: float) -> None:
        """速度スライダーのリリース時に新しい速度で再生を再開"""
        self.speed_var.set(speed)
        resume = self._speed_was_playing or self.player.is_playing
        self._speed_was_playing = False
        if resume and self._stop_player():
            self._start()

    # ------------------------------------------------------------------
    # トラックミュート
    # ------------------------------------------------------------------

    def on_track_double_click(self, event) -> None:
        item = self.track_tree.identify_row(event.y)
        if not item:
            return
        track_number = int(self.track_tree.item(item, 'text').removeprefix('Track '))

        if track_number in self.muted_tracks:
            self.muted_tracks.remove(track_number)
            status = "ON"
            self.log(f"トラック {track_number} をミュート解除しました")
        else:
            self.muted_tracks.add(track_number)
            status = "MUTED"
            self.log(f"トラック {track_number} をミュートしました")

        self.track_tree.set(item, 'muted', status)

    # ------------------------------------------------------------------
    # 表示更新
    # ------------------------------------------------------------------

    def update_playlist_display(self) -> None:
        self.playlist_tree.delete(*self.playlist_tree.get_children())
        for filename, status, is_current in self.playlist_mgr.get_display_items(
            self.player.is_playing
        ):
            item = self.playlist_tree.insert('', 'end', text=filename, values=(status,))
            if is_current:
                self.playlist_tree.selection_set(item)
                self.playlist_tree.focus(item)
                self.playlist_tree.see(item)

    def _display_midi_info(self) -> None:
        if not self.midi_info:
            return
        note_range = (
            f"{midi_to_note_name(min(self.note_to_key))}-"
            f"{midi_to_note_name(max(self.note_to_key))}"
            if self.note_to_key else "なし"
        )
        bpm_info = str(self.midi_info['bpm'])
        if self.midi_info['bpm_changes']:
            bpm_info += f" (平均, {self.midi_info['bpm_changes']}回変化)"
        text = (
            f"ファイル名: {self.midi_info['filename']}\n"
            f"フォーマット: Type {self.midi_info['format']}\n"
            f"BPM: {bpm_info}\n"
            f"総時間: {self.midi_info['total_time']:.2f} 秒\n"
            f"トラック数: {self.midi_info['track_count']}\n"
            f"時間分解能: {self.midi_info['ticks_per_beat']} ticks/beat\n"
            f"キーイベント数: {self.key_event_count}\n"
            f"対応音域: {note_range} "
            f"({self._mode_name()})\n"
        )
        self.info_text.delete(1.0, tk.END)
        self.info_text.insert(1.0, text)

    def _display_track_info(self) -> None:
        if not self.midi_info:
            return
        displayed = 0
        for track in self.midi_info['tracks']:
            if track['note_count'] == 0:
                continue
            instruments_str = ', '.join(track['instruments']) if track['instruments'] else 'なし'
            muted_str = "MUTED" if track['track_number'] in self.muted_tracks else "ON"
            self.track_tree.insert(
                '', 'end',
                text=f"Track {track['track_number']}",
                values=(
                    track['name'] or '(名前なし)',
                    instruments_str,
                    str(track['note_count']),
                    f"{track['duration']:.2f}",
                    muted_str,
                ),
            )
            displayed += 1
        self.log(f"音符を含むトラック: {displayed}/{self.midi_info['track_count']}個")

    def _update_speed_label(self, *args) -> None:
        self.speed_label.config(text=f"{self._speed():.1f}x")

    def _speed(self) -> float:
        """表示と同じ0.1刻みの再生速度"""
        return round(self.speed_var.get(), 1)

    # ------------------------------------------------------------------
    # ユーティリティ
    # ------------------------------------------------------------------

    def log(self, *messages: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.status_text.insert(
            tk.END, ''.join(f"[{timestamp}] {message}\n" for message in messages)
        )
        # 長時間再生でログが際限なく増えないよう、古い行を捨てる
        self.status_text.delete('1.0', f'end-{MAX_LOG_LINES + 1}l')
        self.status_text.see(tk.END)

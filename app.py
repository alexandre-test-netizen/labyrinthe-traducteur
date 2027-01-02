from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.platform == "win32" and getattr(sys, "frozen", False):
    _base = Path(sys.executable).resolve().parent
    _internal = Path(getattr(sys, "_MEIPASS", _base / "_internal"))
    _dll_dirs = [
        str(d) for d in (_base, _internal, _internal / "sentencepiece") if d.is_dir()
    ]
    for _d in _dll_dirs:
        try:
            os.add_dll_directory(_d)
        except OSError:
            pass
    if _dll_dirs:
        os.environ["PATH"] = os.pathsep.join(_dll_dirs + [os.environ.get("PATH", "")])

import datetime
import json
import gc
import re
import signal
import multiprocessing
import queue
import subprocess
import threading
import time
import traceback
from tkinter import filedialog, font as tkfont, messagebox, ttk
from urllib.parse import unquote, urlparse

import customtkinter as ctk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _DND_IMPORTED = True
except Exception:
    DND_FILES = None
    TkinterDnD = None
    _DND_IMPORTED = False

from subtitle_engine import (
    BILINGUAL_EN_IT,
    BILINGUAL_FR_IT,
    ENGINE_ARGOS,
    ENGINE_NLLB_1_3B,
    DEFAULT_FONT_SIZE_LABEL,
    ENGINE_NLLB_600M,
    LABYRINTHE_BG_COLORS,
    LABYRINTHE_BG_DEFAULT,
    LABYRINTHE_FONT_FILE,
    SUBTITLE_FONT_SIZES,
    NOISE_REDUCTION_DEFAULT,
    NOISE_REDUCTION_MODES,
    TRANSLATION_ENGINES,
    VAD_OFF,
    VAD_SOFT,
    VAD_STRICT,
    LANGUAGES,
    STYLE_LABYRINTHE,
    SUBTITLE_STYLES,
    VIDEO_EXTENSIONS,
    WHISPER_MODELS,
    CancelledError,
    ProcessResult,
    SubtitleDraft,
    expected_output_path,
    find_ffmpeg,
    find_font,
    format_srt_time,
    get_video_duration,
    list_folder_videos,
    load_whisper_model,
    prepare_subtitles,
    process_video,
    render_subtitles,
)

if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "DuLabyrinthe.Traducteur"
        )
    except Exception:
        pass

APP_TITLE = "Du Labyrinthe aux Hypothèses - Traducteur"
MODE_NORMAL = "Normal"
MODE_FR_IT = "FR / IT"
MODE_EN_IT = "EN / IT"
BILINGUAL_MODE_TO_PAIR: dict[str, str] = {
    MODE_FR_IT: BILINGUAL_FR_IT,
    MODE_EN_IT: BILINGUAL_EN_IT,
}
BATCH_SUBDIR_NAME = "traduits"
OUTPUT_MODES = ("Fichier .srt", "MKV activable", "MP4 incrusté")
TAB_PARAMS = "Paramètres"
TAB_EDITOR = "Éditeur"

EDITOR_FONT_MIN = 12
EDITOR_FONT_MAX = 28
EDITOR_FONT_STEP = 2
EDITOR_FONT_DEFAULT = 16

# Évite les plantages de stdout/stderr avec PyInstaller --windowed
class _DummyStream:
    def write(self, _data: str) -> int:
        return 0

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


if sys.stdout is None:
    sys.stdout = _DummyStream()  # type: ignore[assignment]
if sys.stderr is None:
    sys.stderr = _DummyStream()  # type: ignore[assignment]


def log_error(context: str, details: str) -> None:
    try:
        base_dir = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent
        )
        log_path = base_dir / "erreur.log"
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {context}\n{details.rstrip()}\n{'-' * 60}\n")
    except Exception:
        pass


def _settings_path() -> Path:
    base_dir = (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent
    )
    return base_dir / "settings.json"


def _load_settings() -> dict:
    try:
        path = _settings_path()
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


_SETTINGS_LOCK = threading.Lock()


def _save_settings(data: dict) -> None:
    tmp_path: Path | None = None
    try:
        path = _settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(
            f".{path.stem}_{os.getpid()}_{threading.get_ident()}.tmp"
        )
        tmp_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        pass
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _extract_saved_prefs(data: dict) -> dict:
    raw = data.get("last_settings")
    if not isinstance(raw, dict):
        raw = {}

    qual = raw.get("qual")
    engine = raw.get("engine")
    vad = raw.get("vad")
    subdir = raw.get("subdir")
    skip_existing = raw.get("skip_existing")
    tgt = raw.get("tgt")
    output_mode = raw.get("output_mode")
    style = raw.get("style")
    lab_bg = raw.get("lab_bg")
    font_size = raw.get("font_size")
    editor_font_size = raw.get("editor_font_size")
    if (
        isinstance(editor_font_size, (int, float))
        and not isinstance(editor_font_size, bool)
    ):
        editor_font_size = max(
            EDITOR_FONT_MIN,
            min(EDITOR_FONT_MAX, int(round(editor_font_size))),
        )
    else:
        editor_font_size = EDITOR_FONT_DEFAULT

    return {
        "qual": (
            qual
            if isinstance(qual, str) and qual in WHISPER_MODELS
            else "Précise (medium)"
        ),
        "engine": (
            engine
            if isinstance(engine, str) and engine in TRANSLATION_ENGINES
            else ENGINE_ARGOS
        ),
        "vad": (
            vad
            if isinstance(vad, str) and vad in NOISE_REDUCTION_MODES
            else NOISE_REDUCTION_DEFAULT
        ),
        "subdir": subdir if isinstance(subdir, bool) else True,
        "skip_existing": skip_existing if isinstance(skip_existing, bool) else True,
        "tgt": tgt if isinstance(tgt, str) and tgt in LANGUAGES else "Français",
        "output_mode": (
            output_mode
            if isinstance(output_mode, str) and output_mode in OUTPUT_MODES
            else "MP4 incrusté"
        ),
        "style": (
            style
            if isinstance(style, str) and style in SUBTITLE_STYLES
            else STYLE_LABYRINTHE
        ),
        "lab_bg": (
            lab_bg
            if isinstance(lab_bg, str) and lab_bg in LABYRINTHE_BG_COLORS
            else LABYRINTHE_BG_DEFAULT
        ),
        "font_size": (
            font_size
            if isinstance(font_size, str) and font_size in SUBTITLE_FONT_SIZES
            else DEFAULT_FONT_SIZE_LABEL
        ),
        "editor_font_size": editor_font_size,
    }


def _save_run_prefs(prefs: dict) -> None:
    with _SETTINGS_LOCK:
        settings = _load_settings()
        current = settings.get("last_settings")
        current = dict(current) if isinstance(current, dict) else {}
        for key in (
            "qual",
            "engine",
            "vad",
            "subdir",
            "skip_existing",
            "lab_bg",
            "font_size",
            "editor_font_size",
        ):
            if key in prefs:
                current[key] = prefs[key]
        if prefs.get("save_normal"):
            for key in ("tgt", "output_mode", "style"):
                if key in prefs:
                    current[key] = prefs[key]
        settings["last_settings"] = current
        _save_settings(settings)


def _save_style_prefs(lab_bg: str, font_size: str) -> None:
    _save_run_prefs({"lab_bg": lab_bg, "font_size": font_size})


def _save_editor_font_size(size: int) -> None:
    _save_run_prefs({"editor_font_size": int(size)})


def _terminate_child_ffmpeg() -> None:
    """Arrête tout processus descendant ffmpeg/ffprobe lié à cette instance (Linux)."""
    if not sys.platform.startswith("linux"):
        return
    my_pid = os.getpid()
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return

    children_map: dict[int, list[int]] = {}
    try:
        for entry in proc_dir.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_text = (entry / "stat").read_text(
                    encoding="utf-8", errors="ignore"
                )
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                rest = stat_text[rparen + 2 :].split()
                ppid = int(rest[1])
                children_map.setdefault(ppid, []).append(int(entry.name))
            except Exception:
                continue

        stack = list(children_map.get(my_pid, []))
        seen: set[int] = set()
        killed: list[int] = []
        while stack:
            cpid = stack.pop()
            if cpid in seen:
                continue
            seen.add(cpid)
            stack.extend(children_map.get(cpid, []))
            try:
                comm = (
                    (proc_dir / str(cpid) / "comm")
                    .read_text(encoding="utf-8", errors="ignore")
                    .strip()
                    .lower()
                )
                if comm in ("ffmpeg", "ffprobe"):
                    os.kill(cpid, signal.SIGTERM)
                    killed.append(cpid)
            except Exception:
                continue

        if killed:
            time.sleep(0.15)
            for cpid in killed:
                try:
                    os.kill(cpid, signal.SIGKILL)
                except Exception:
                    pass
    except Exception:
        pass


def _install_global_error_hooks() -> None:
    def _sys_hook(exc_type, exc_val, exc_tb) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        log_error("Erreur fatale", tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        tb = "".join(
            traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback
            )
        )
        log_error(f"Erreur thread ({args.thread.name if args.thread else '?'})", tb)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def _find_icon_file(filename: str = "icon.ico") -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / filename)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / filename)
    candidates.append(Path(__file__).resolve().parent / filename)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _short_name(name: str, max_len: int = 50) -> str:
    if len(name) <= max_len:
        return name
    half = (max_len - 1) // 2
    return name[:half] + "…" + name[-(max_len - half - 1) :]


def _format_eta(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return f"{secs} s"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins} min {rem_s:02d} s" if rem_s else f"{mins} min"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs} h {rem_m:02d} min"


if _DND_IMPORTED and TkinterDnD is not None:

    class _AppBase(ctk.CTk, TkinterDnD.DnDWrapper):
        pass

else:

    class _AppBase(ctk.CTk):
        pass


class SubtitleTranslatorApp(_AppBase):
    def __init__(self) -> None:
        super().__init__()
        self._apply_window_icon()
        if sys.platform == "win32":
            self.after(250, self._apply_window_icon)

        self._dnd_enabled = False
        if _DND_IMPORTED and TkinterDnD is not None:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self._dnd_enabled = True
            except Exception:
                log_error("Initialisation glisser-déposer", traceback.format_exc())
                self._dnd_enabled = False

        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.title(APP_TITLE)
        try:
            win_scaling = float(self._get_window_scaling())
        except Exception:
            win_scaling = 1.0
        if win_scaling <= 0:
            win_scaling = 1.0
        self._win_scaling = win_scaling
        logical_w = self.winfo_screenwidth() / win_scaling
        logical_h = self.winfo_screenheight() / win_scaling
        win_w = min(740, max(620, int(logical_w * 0.90)))
        win_h = min(780, max(480, int(logical_h * 0.82)))
        self._base_win_w = win_w
        self._base_win_h = win_h
        self._editor_win_w = min(1080, max(win_w, int(logical_w * 0.92)))
        self._editor_win_h = min(840, max(win_h, int(logical_h * 0.86)))
        self._current_tab = TAB_PARAMS
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(600, 480)

        self._draft: SubtitleDraft | None = None
        self._draft_original_texts: list[str] = []
        self._draft_run_prefs: dict | None = None
        self._draft_dirty = False
        self._selected_idx: int | None = None
        self._loading_editor_row = False
        self._last_hit_range: tuple[int, int, int] | None = None

        self.video_path: Path | None = None
        self.folder_path: Path | None = None
        self.folder_videos: list[Path] = []
        self.folder_excluded_count: int = 0

        self.last_output: Path | None = None
        saved_settings = _load_settings()
        saved_dir = saved_settings.get("last_dir")
        self.last_dir: Path | None = (
            Path(saved_dir) if isinstance(saved_dir, str) and saved_dir else None
        )
        self._startup_prefs = _extract_saved_prefs(saved_settings)
        self._editor_font_size: int = self._startup_prefs["editor_font_size"]
        self._tree_font: tkfont.Font | None = None
        self._tree_heading_font: tkfont.Font | None = None
        self._editor_box_font = ctk.CTkFont(size=self._editor_font_size)
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.graceful_stop_event = threading.Event()
        self.is_running = False
        self._closing = False
        self._worker_thread: threading.Thread | None = None
        self.protocol("WM_DELETE_WINDOW", self._on_quit_click)
        self._is_batch_running = False
        self._saved_normal_settings: tuple[str, str, str] | None = (
            self._startup_prefs["tgt"],
            self._startup_prefs["output_mode"],
            self._startup_prefs["style"],
        )

        self._build_ui()
        self._register_window_drop_zone()
        self._apply_mode_ui_state()
        self._refresh_subtitle_preview()
        self._refresh_engine_vad_note()
        self._set_editor_enabled(False)
        self._apply_batch_options_state()
        self._refresh_primary_btn_label()
        self.bind("<Control-f>", self._on_ctrl_f)
        self.bind("<Control-F>", self._on_ctrl_f)
        for seq in ("<Control-plus>", "<Control-equal>", "<Control-KP_Add>"):
            self.bind(seq, lambda _e: self._on_editor_zoom_key(EDITOR_FONT_STEP))
        for seq in ("<Control-minus>", "<Control-KP_Subtract>"):
            self.bind(seq, lambda _e: self._on_editor_zoom_key(-EDITOR_FONT_STEP))
        for seq in ("<Control-0>", "<Control-KP_0>"):
            self.bind(seq, self._on_editor_zoom_reset_key)
        self.after(100, self._poll_queue)
        if len(sys.argv) > 1:
            candidate = Path(sys.argv[1])
            if candidate.is_file():
                self.after(150, lambda p=candidate: self._preload_video(p))

    def _apply_window_icon(self) -> None:
        if sys.platform == "win32":
            ico = _find_icon_file("icon.ico")
            if ico is not None:
                try:
                    self.iconbitmap(str(ico))
                except Exception:
                    pass
        else:
            png = _find_icon_file("icon.png")
            if png is not None:
                try:
                    import tkinter as tk

                    self._icon_photo = tk.PhotoImage(file=str(png))
                    self.iconphoto(True, self._icon_photo)
                except Exception:
                    pass

    def report_callback_exception(self, exc, val, tb) -> None:
        details = "".join(traceback.format_exception(exc, val, tb))
        log_error("Erreur interface Tkinter", details)
        messagebox.showerror(
            "Erreur inattendue", f"{val}\n\nDétail enregistré dans erreur.log."
        )

    def _build_ui(self) -> None:
        # Pied de page fixe : toujours visible, même sur écran court ou mis à l'échelle
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=24, pady=(4, 12))

        ctk.CTkFrame(footer, height=1, fg_color=("gray75", "gray30")).pack(
            fill="x", pady=(0, 8)
        )

        # Barre de boutons d'action (accueil : 1 bouton ; lot actif : arrêt propre + annulation immédiate)
        self.action_row = ctk.CTkFrame(footer, fg_color="transparent")
        self.action_row.pack(fill="x", pady=(0, 8))

        self.graceful_stop_btn = ctk.CTkButton(
            self.action_row,
            text="Finir en cours puis arrêter",
            height=40,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color=("#b9770e", "#d68910"),
            hover_color=("#9a620b", "#b7770d"),
            command=self._on_graceful_stop_click,
        )

        self.run_btn = ctk.CTkButton(
            self.action_row,
            text="Traduire les sous-titres",
            height=40,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=("#1f8b4c", "#239b56"),
            hover_color=("#186f3c", "#1d8348"),
            command=self._on_primary_click,
        )
        self.run_btn.pack(side="left", fill="x", expand=True)

        # Progression fichier en cours
        self.progress = ctk.CTkProgressBar(footer, height=10)
        self.progress.set(0.0)
        self.progress.pack(fill="x", pady=(0, 3))

        self.status_label = ctk.CTkLabel(
            footer,
            text="Prêt.",
            anchor="w",
            wraplength=560,
            justify="left",
            text_color=("gray25", "gray80"),
        )
        self.status_label.pack(fill="x", pady=(0, 6))

        # Progression globale du lot + estimation du temps restant
        self.batch_progress = ctk.CTkProgressBar(
            footer,
            height=10,
            progress_color=("#1f8b4c", "#2ecc71"),
        )
        self.batch_progress.set(0.0)
        self.batch_progress.pack(fill="x", pady=(0, 3))

        self.batch_status_label = ctk.CTkLabel(
            footer,
            text="Lot : mode vidéo unique",
            anchor="w",
            wraplength=560,
            justify="left",
            font=ctk.CTkFont(size=12),
            text_color=("gray45", "gray60"),
        )
        self.batch_status_label.pack(fill="x", pady=(0, 8))

        # Boutons bas de fenêtre côte à côte (gain vertical)
        bottom_btn_row = ctk.CTkFrame(footer, fg_color="transparent")
        bottom_btn_row.pack(fill="x")

        self.open_btn = ctk.CTkButton(
            bottom_btn_row,
            text="Ouvrir le dossier du fichier",
            height=34,
            state="disabled",
            fg_color="transparent",
            border_width=1,
            text_color=("gray20", "gray90"),
            command=self._open_output_folder,
        )
        self.open_btn.pack(side="left", padx=(0, 10))

        self.quit_btn = ctk.CTkButton(
            bottom_btn_row,
            text="Quitter",
            width=150,
            height=34,
            fg_color=("#B84040", "#8F3030"),
            hover_color=("#963232", "#702424"),
            text_color="white",
            command=self._on_quit_click,
        )
        self.quit_btn.pack(side="right")

        # Zone supérieure à onglets : Paramètres / Éditeur
        self.tabview = ctk.CTkTabview(self, command=self._on_tab_change)
        self.tabview.pack(side="top", fill="both", expand=True, padx=16, pady=(6, 0))
        tab_params = self.tabview.add(TAB_PARAMS)
        tab_editor = self.tabview.add(TAB_EDITOR)
        self.tabview.set(TAB_PARAMS)

        # Onglet Paramètres : zone défilable existante
        container = ctk.CTkScrollableFrame(tab_params, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=0, pady=0)

        # En-tête
        ctk.CTkLabel(
            container,
            text="Du Labyrinthe aux Hypothèses",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            container,
            text="Traducteur de sous-titres phrase par phrase (100 % hors-ligne après le 1er téléchargement)",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(anchor="w", pady=(2, 10))

        # Clic 1 : choix d'une vidéo OU d'un dossier entier
        self._default_drop_border = ("gray65", "gray38")
        self.file_row = ctk.CTkFrame(
            container,
            border_width=2,
            border_color=self._default_drop_border,
            corner_radius=10,
        )
        self.file_row.pack(fill="x", pady=(0, 6))
        self._default_drop_fg = self.file_row.cget("fg_color")

        file_inner = ctk.CTkFrame(self.file_row, fg_color="transparent")
        file_inner.pack(fill="x", padx=12, pady=8)

        btn_col = ctk.CTkFrame(file_inner, fg_color="transparent")
        btn_col.pack(side="left")

        self.pick_btn = ctk.CTkButton(
            btn_col,
            text="1. Choisir une vidéo…",
            width=185,
            height=32,
            command=self._choose_video,
        )
        self.pick_btn.pack(fill="x", pady=(0, 5))

        self.pick_folder_btn = ctk.CTkButton(
            btn_col,
            text="Choisir un dossier…",
            width=185,
            height=32,
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=self._choose_folder,
        )
        self.pick_folder_btn.pack(fill="x")

        file_text_box = ctk.CTkFrame(file_inner, fg_color="transparent")
        file_text_box.pack(side="left", fill="x", expand=True, padx=(14, 4))

        self.file_label = ctk.CTkLabel(
            file_text_box,
            text="Aucune vidéo ni dossier sélectionné",
            anchor="w",
            text_color=("gray25", "gray80"),
        )
        self.file_label.pack(fill="x")

        hint_text = (
            "Ou glissez-déposez une vidéo dans la fenêtre — pour un lot, cliquez sur « Choisir un dossier… »"
            if self._dnd_enabled
            else "Formats acceptés : mp4, mkv, webm, mov, avi…"
        )
        self.drop_hint_label = ctk.CTkLabel(
            file_text_box,
            text=hint_text,
            anchor="w",
            wraplength=360,
            justify="left",
            font=ctk.CTkFont(size=11),
            text_color=("gray45", "gray60"),
        )
        self.drop_hint_label.pack(fill="x", pady=(2, 0))

        # Options de lot (actives uniquement quand un dossier est sélectionné)
        batch_opts_row = ctk.CTkFrame(container, fg_color="transparent")
        batch_opts_row.pack(fill="x", pady=(0, 8))

        self.subdir_var = ctk.BooleanVar(value=self._startup_prefs["subdir"])
        self.subdir_chk = ctk.CTkCheckBox(
            batch_opts_row,
            text=f"Ranger les sorties dans « {BATCH_SUBDIR_NAME}/ »",
            variable=self.subdir_var,
            font=ctk.CTkFont(size=12),
        )
        self.subdir_chk.pack(side="left", padx=(2, 20))

        self.skip_existing_var = ctk.BooleanVar(
            value=self._startup_prefs["skip_existing"]
        )
        self.skip_existing_chk = ctk.CTkCheckBox(
            batch_opts_row,
            text="Ignorer les vidéos déjà traduites",
            variable=self.skip_existing_var,
            font=ctk.CTkFont(size=12),
        )
        self.skip_existing_chk.pack(side="left")

        # Langues & qualité Whisper
        opts_frame = ctk.CTkFrame(container)
        opts_frame.pack(fill="x", pady=(0, 8))
        opts_frame.grid_columnconfigure((0, 1, 2), weight=1, uniform="col")

        ctk.CTkLabel(opts_frame, text="Langue audio").grid(
            row=0, column=0, sticky="w", padx=12, pady=(8, 2)
        )
        self.tgt_label = ctk.CTkLabel(opts_frame, text="Traduire vers")
        self.tgt_label.grid(row=0, column=1, sticky="w", padx=12, pady=(8, 2))
        ctk.CTkLabel(opts_frame, text="Qualité Whisper").grid(
            row=0, column=2, sticky="w", padx=12, pady=(8, 2)
        )

        self.src_var = ctk.StringVar(value="Détection auto")
        self.src_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.src_var,
            values=["Détection auto"] + list(LANGUAGES.keys()),
        )
        self.src_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))

        self.tgt_var = ctk.StringVar(value="Français")
        self.tgt_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.tgt_var,
            values=list(LANGUAGES.keys()),
        )
        self.tgt_menu.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 8))

        self.qual_var = ctk.StringVar(value=self._startup_prefs["qual"])
        self.qual_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.qual_var,
            values=list(WHISPER_MODELS.keys()),
        )
        self.qual_menu.grid(row=1, column=2, sticky="ew", padx=12, pady=(0, 8))

        ctk.CTkLabel(opts_frame, text="Moteur de traduction").grid(
            row=2, column=0, sticky="w", padx=12, pady=(0, 2)
        )
        ctk.CTkLabel(opts_frame, text="Réduction de bruit (VAD)").grid(
            row=2, column=1, columnspan=2, sticky="w", padx=12, pady=(0, 2)
        )

        self.engine_var = ctk.StringVar(value=self._startup_prefs["engine"])
        self.engine_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.engine_var,
            values=TRANSLATION_ENGINES,
            command=self._on_engine_or_vad_change,
        )
        self.engine_menu.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 4))

        self.vad_var = ctk.StringVar(value=self._startup_prefs["vad"])
        self.vad_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.vad_var,
            values=list(NOISE_REDUCTION_MODES.keys()),
            command=self._on_engine_or_vad_change,
        )
        self.vad_menu.grid(
            row=3, column=1, columnspan=2, sticky="ew", padx=12, pady=(0, 4)
        )

        self.engine_vad_note_label = ctk.CTkLabel(
            opts_frame,
            text="",
            anchor="w",
            wraplength=560,
            justify="left",
            font=ctk.CTkFont(size=11),
            text_color=("gray35", "gray65"),
        )
        self.engine_vad_note_label.grid(
            row=4, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 8)
        )

        # Mode bilingue + Format de sortie + style d'incrustation
        out_frame = ctk.CTkFrame(container)
        out_frame.pack(fill="x", pady=(0, 8))

        bilingual_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        bilingual_row.pack(fill="x", padx=12, pady=(8, 2))
        ctk.CTkLabel(bilingual_row, text="Mode").pack(side="left")

        self.bilingual_mode_var = ctk.StringVar(value=MODE_FR_IT)
        self.bilingual_seg = ctk.CTkSegmentedButton(
            bilingual_row,
            values=[MODE_NORMAL, MODE_FR_IT, MODE_EN_IT],
            variable=self.bilingual_mode_var,
            command=self._on_bilingual_mode_change,
        )
        self.bilingual_seg.pack(side="right")

        self.bilingual_note_label = ctk.CTkLabel(
            out_frame,
            text="",
            anchor="e",
            font=ctk.CTkFont(size=11),
            text_color=("gray35", "gray65"),
        )
        self.bilingual_note_label.pack(fill="x", padx=12, pady=(0, 4))

        mode_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        mode_row.pack(fill="x", padx=12, pady=(0, 6))
        self.mode_label = ctk.CTkLabel(mode_row, text="Format de sortie")
        self.mode_label.pack(side="left")

        self.mode_var = ctk.StringVar(value="MP4 incrusté")
        self.mode_seg = ctk.CTkSegmentedButton(
            mode_row,
            values=["Fichier .srt", "MKV activable", "MP4 incrusté"],
            variable=self.mode_var,
            command=self._on_mode_change,
        )
        self.mode_seg.pack(side="right")

        style_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        style_row.pack(fill="x", padx=12, pady=(0, 6))
        self.style_label = ctk.CTkLabel(style_row, text="Style (MP4 incrusté)")
        self.style_label.pack(side="left")

        self.style_var = ctk.StringVar(value=STYLE_LABYRINTHE)
        self.style_menu = ctk.CTkOptionMenu(
            style_row,
            variable=self.style_var,
            values=SUBTITLE_STYLES,
            width=240,
            command=self._on_style_change,
        )
        self.style_menu.pack(side="right")

        lab_bg_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        lab_bg_row.pack(fill="x", padx=12, pady=(0, 6))
        self.lab_bg_label = ctk.CTkLabel(lab_bg_row, text="Fond Labyrinthe")
        self.lab_bg_label.pack(side="left")

        lab_bg_right = ctk.CTkFrame(lab_bg_row, fg_color="transparent")
        lab_bg_right.pack(side="right")

        self.lab_bg_var = ctk.StringVar(value=self._startup_prefs["lab_bg"])
        self.lab_bg_menu = ctk.CTkOptionMenu(
            lab_bg_right,
            variable=self.lab_bg_var,
            values=list(LABYRINTHE_BG_COLORS.keys()),
            width=166,
            command=self._on_appearance_change,
        )
        self.lab_bg_menu.pack(side="right")

        self.subtitle_preview = ctk.CTkLabel(
            lab_bg_right,
            text="Aperçu",
            width=66,
            height=26,
            corner_radius=5,
            font=ctk.CTkFont(size=11, weight="bold"),
        )
        self.subtitle_preview.pack(side="right", padx=(0, 8))

        font_size_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        font_size_row.pack(fill="x", padx=12, pady=(0, 8))
        self.font_size_label = ctk.CTkLabel(
            font_size_row, text="Taille de police (MP4)"
        )
        self.font_size_label.pack(side="left")

        self.font_size_var = ctk.StringVar(value=self._startup_prefs["font_size"])
        self.font_size_menu = ctk.CTkOptionMenu(
            font_size_row,
            variable=self.font_size_var,
            values=list(SUBTITLE_FONT_SIZES.keys()),
            width=240,
            command=self._on_appearance_change,
        )
        self.font_size_menu.pack(side="right")

        # Option d'édition préalable (décochée par défaut, non sauvegardée, vidéo unique)
        edit_opt_frame = ctk.CTkFrame(container)
        edit_opt_frame.pack(fill="x", pady=(0, 8))

        self.edit_before_render_var = ctk.BooleanVar(value=False)
        self.edit_before_render_chk = ctk.CTkCheckBox(
            edit_opt_frame,
            text="Modifier les sous-titres avant génération (vidéo unique)",
            variable=self.edit_before_render_var,
            font=ctk.CTkFont(size=12),
            command=self._refresh_primary_btn_label,
        )
        self.edit_before_render_chk.pack(anchor="w", padx=12, pady=(8, 2))

        self.edit_opt_note_label = ctk.CTkLabel(
            edit_opt_frame,
            text="Décochée par défaut. Ouvre l'onglet Éditeur après la traduction avant l'export final.",
            anchor="w",
            wraplength=560,
            justify="left",
            font=ctk.CTkFont(size=11),
            text_color=("gray35", "gray65"),
        )
        self.edit_opt_note_label.pack(fill="x", padx=12, pady=(0, 8))

        self._build_editor_tab(tab_editor)

    def _build_editor_tab(self, parent: ctk.CTkFrame) -> None:
        # 1. Bandeau récapitulatif des paramètres figés
        header_frame = ctk.CTkFrame(parent)
        header_frame.pack(fill="x", padx=6, pady=(4, 6))

        top_row = ctk.CTkFrame(header_frame, fg_color="transparent")
        top_row.pack(fill="x", padx=12, pady=(8, 2))

        self.editor_title_label = ctk.CTkLabel(
            top_row,
            text="Aucun brouillon chargé",
            anchor="w",
            font=ctk.CTkFont(size=13, weight="bold"),
        )
        self.editor_title_label.pack(side="left", fill="x", expand=True)

        zoom_row = ctk.CTkFrame(top_row, fg_color="transparent")
        zoom_row.pack(side="right", padx=(12, 0))

        ctk.CTkLabel(
            zoom_row,
            text="Texte :",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(side="left", padx=(0, 4))

        self.editor_font_minus_btn = ctk.CTkButton(
            zoom_row,
            text="−",
            width=30,
            height=26,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=lambda: self._change_editor_font_size(-EDITOR_FONT_STEP),
        )
        self.editor_font_minus_btn.pack(side="left")

        self.editor_font_size_label = ctk.CTkLabel(
            zoom_row,
            text=str(self._editor_font_size),
            width=32,
            anchor="center",
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.editor_font_size_label.pack(side="left", padx=2)

        self.editor_font_plus_btn = ctk.CTkButton(
            zoom_row,
            text="+",
            width=30,
            height=26,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=lambda: self._change_editor_font_size(EDITOR_FONT_STEP),
        )
        self.editor_font_plus_btn.pack(side="left")

        self.editor_count_label = ctk.CTkLabel(
            top_row,
            text="",
            anchor="e",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        )
        self.editor_count_label.pack(side="right")

        self.editor_params_label = ctk.CTkLabel(
            header_frame,
            text=(
                "Cochez « Modifier les sous-titres avant génération » dans l'onglet "
                "Paramètres puis lancez une vidéo unique."
            ),
            anchor="w",
            wraplength=920,
            justify="left",
            font=ctk.CTkFont(size=11),
            text_color=("gray35", "gray65"),
        )
        self.editor_params_label.pack(fill="x", padx=12, pady=(0, 8))

        # 2. Barre Rechercher / Remplacer (sur la piste éditable uniquement)
        sr_frame = ctk.CTkFrame(parent)
        sr_frame.pack(fill="x", padx=6, pady=(0, 6))

        sr_row = ctk.CTkFrame(sr_frame, fg_color="transparent")
        sr_row.pack(fill="x", padx=10, pady=(7, 2))

        self.find_entry = ctk.CTkEntry(
            sr_row,
            placeholder_text="Rechercher…",
            height=30,
        )
        self.find_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.find_entry.bind("<Return>", lambda _e: self._find_next())

        self.replace_entry = ctk.CTkEntry(
            sr_row,
            placeholder_text="Remplacer par…",
            height=30,
        )
        self.replace_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.replace_entry.bind("<Return>", lambda _e: self._replace_current())

        self.match_case_var = ctk.BooleanVar(value=False)
        self.match_case_chk = ctk.CTkCheckBox(
            sr_row,
            text="Aa",
            variable=self.match_case_var,
            width=48,
            font=ctk.CTkFont(size=12),
        )
        self.match_case_chk.pack(side="left", padx=(0, 6))

        self.find_next_btn = ctk.CTkButton(
            sr_row,
            text="Suivant",
            width=76,
            height=30,
            command=self._find_next,
        )
        self.find_next_btn.pack(side="left", padx=(0, 5))

        self.replace_btn = ctk.CTkButton(
            sr_row,
            text="Remplacer",
            width=92,
            height=30,
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=self._replace_current,
        )
        self.replace_btn.pack(side="left", padx=(0, 5))

        self.replace_all_btn = ctk.CTkButton(
            sr_row,
            text="Tout rempl.",
            width=96,
            height=30,
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=self._replace_all,
        )
        self.replace_all_btn.pack(side="left")

        self.search_status_label = ctk.CTkLabel(
            sr_frame,
            text="Ctrl+F pour rechercher dans la traduction.",
            anchor="w",
            font=ctk.CTkFont(size=11),
            text_color=("gray40", "gray65"),
        )
        self.search_status_label.pack(fill="x", padx=12, pady=(0, 6))

        # 3. Vue maître : liste légère des phrases (ttk.Treeview)
        tree_frame = ctk.CTkFrame(parent)
        tree_frame.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        self._apply_treeview_style()
        self.cue_tree = ttk.Treeview(
            tree_frame,
            columns=("num", "start", "end", "text"),
            show="headings",
            selectmode="browse",
            style="Lab.Treeview",
        )
        self.cue_tree.heading("num", text="N°")
        self.cue_tree.heading("start", text="Début")
        self.cue_tree.heading("end", text="Fin")
        self.cue_tree.heading("text", text="Traduction (aperçu)")

        self.cue_tree.column("num", width=58, minwidth=46, anchor="center", stretch=False)
        self.cue_tree.column("start", width=98, minwidth=86, anchor="center", stretch=False)
        self.cue_tree.column("end", width=98, minwidth=86, anchor="center", stretch=False)
        self.cue_tree.column("text", width=560, minwidth=220, anchor="w", stretch=True)

        tree_scroll = ctk.CTkScrollbar(
            tree_frame,
            orientation="vertical",
            command=self.cue_tree.yview,
        )
        self.cue_tree.configure(yscrollcommand=tree_scroll.set)
        tree_scroll.pack(side="right", fill="y", padx=(0, 4), pady=4)
        self.cue_tree.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        self.cue_tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        # 4. Vue détail : source (lecture seule) à gauche | traduction (1 seul champ) à droite
        detail_frame = ctk.CTkFrame(parent)
        detail_frame.pack(fill="x", padx=6, pady=(0, 4))
        detail_frame.grid_columnconfigure((0, 1), weight=1, uniform="ed")

        self.editor_src_label = ctk.CTkLabel(
            detail_frame,
            text="Source — lecture seule",
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=("gray30", "gray75"),
        )
        self.editor_src_label.grid(row=0, column=0, sticky="w", padx=(10, 6), pady=(8, 2))

        self.editor_tgt_label = ctk.CTkLabel(
            detail_frame,
            text="Traduction — modifiable",
            anchor="w",
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.editor_tgt_label.grid(row=0, column=1, sticky="w", padx=(6, 10), pady=(8, 2))

        self.editor_src_box = ctk.CTkTextbox(
            detail_frame,
            height=self._editor_box_height(),
            wrap="word",
            font=self._editor_box_font,
            state="disabled",
            fg_color=("gray90", "gray20"),
            text_color=("gray25", "gray80"),
        )
        self.editor_src_box.grid(row=1, column=0, sticky="nsew", padx=(10, 6), pady=(0, 6))

        self.editor_tgt_box = ctk.CTkTextbox(
            detail_frame,
            height=self._editor_box_height(),
            wrap="word",
            font=self._editor_box_font,
        )
        self.editor_tgt_box.grid(row=1, column=1, sticky="nsew", padx=(6, 10), pady=(0, 6))
        tb = getattr(self.editor_tgt_box, "_textbox", None)
        if tb is not None:
            try:
                tb.tag_config("search_hit", background="#f39c12", foreground="#111111")
            except Exception:
                pass
        self.editor_tgt_box.bind("<KeyRelease>", self._on_editor_text_change)
        self.editor_tgt_box.bind("<FocusOut>", lambda _e: self._commit_current_edit())

        nav_row = ctk.CTkFrame(detail_frame, fg_color="transparent")
        nav_row.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 8))

        self.prev_cue_btn = ctk.CTkButton(
            nav_row,
            text="← Précédente",
            width=116,
            height=30,
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=lambda: self._step_editor_row(-1),
        )
        self.prev_cue_btn.pack(side="left", padx=(0, 6))

        self.next_cue_btn = ctk.CTkButton(
            nav_row,
            text="Suivante →",
            width=116,
            height=30,
            fg_color=("gray55", "gray32"),
            hover_color=("gray45", "gray25"),
            command=lambda: self._step_editor_row(1),
        )
        self.next_cue_btn.pack(side="left", padx=(0, 10))

        self.reset_cue_btn = ctk.CTkButton(
            nav_row,
            text="Rétablir cette phrase",
            width=155,
            height=30,
            fg_color="transparent",
            border_width=1,
            text_color=("gray20", "gray90"),
            command=self._reset_current_cue,
        )
        self.reset_cue_btn.pack(side="left")

        self.discard_draft_btn = ctk.CTkButton(
            nav_row,
            text="Abandonner le brouillon",
            width=172,
            height=30,
            fg_color=("#B84040", "#8F3030"),
            hover_color=("#963232", "#702424"),
            text_color="white",
            command=self._on_discard_draft_click,
        )
        self.discard_draft_btn.pack(side="right")
        self._apply_editor_font_size(save=False)

    def _editor_box_height(self) -> int:
        return min(190, max(105, int(round(self._editor_font_size * 6.5))))

    def _ensure_tree_fonts(self) -> tuple[tkfont.Font, tkfont.Font]:
        if self._tree_font is None or self._tree_heading_font is None:
            base_family = tkfont.nametofont("TkDefaultFont").actual("family")
            self._tree_font = tkfont.Font(family=base_family, size=-16)
            self._tree_heading_font = tkfont.Font(
                family=base_family, size=-14, weight="bold"
            )
        scale = max(1.0, self._win_scaling)
        px_body = int(round(self._editor_font_size * scale))
        px_head = int(round(max(12, self._editor_font_size - 1) * scale))
        self._tree_font.configure(size=-px_body)
        self._tree_heading_font.configure(size=-px_head)
        return self._tree_font, self._tree_heading_font

    def _change_editor_font_size(self, delta: int) -> None:
        new_size = max(
            EDITOR_FONT_MIN,
            min(EDITOR_FONT_MAX, self._editor_font_size + delta),
        )
        if new_size == self._editor_font_size:
            return
        self._editor_font_size = new_size
        self._apply_editor_font_size(save=True)

    def _on_editor_zoom_key(self, delta: int):
        if self._current_tab == TAB_EDITOR:
            self._change_editor_font_size(delta)
            return "break"
        return None

    def _on_editor_zoom_reset_key(self, _event=None):
        if self._current_tab == TAB_EDITOR:
            if self._editor_font_size != EDITOR_FONT_DEFAULT:
                self._editor_font_size = EDITOR_FONT_DEFAULT
                self._apply_editor_font_size(save=True)
            return "break"
        return None

    def _apply_editor_font_size(self, save: bool = False) -> None:
        self._apply_treeview_style()
        self._editor_box_font.configure(size=self._editor_font_size)
        box_h = self._editor_box_height()
        if hasattr(self, "editor_src_box"):
            self.editor_src_box.configure(height=box_h)
        if hasattr(self, "editor_tgt_box"):
            self.editor_tgt_box.configure(height=box_h)
        if hasattr(self, "editor_font_size_label"):
            self.editor_font_size_label.configure(text=str(self._editor_font_size))
        if hasattr(self, "editor_font_minus_btn"):
            self.editor_font_minus_btn.configure(
                state=(
                    "disabled"
                    if self._editor_font_size <= EDITOR_FONT_MIN
                    else "normal"
                )
            )
        if hasattr(self, "editor_font_plus_btn"):
            self.editor_font_plus_btn.configure(
                state=(
                    "disabled"
                    if self._editor_font_size >= EDITOR_FONT_MAX
                    else "normal"
                )
            )
        if save:
            _save_editor_font_size(self._editor_font_size)

    def _apply_treeview_style(self) -> None:
        is_dark = ctk.get_appearance_mode().lower() == "dark"
        if is_dark:
            bg = "#2b2b2b"
            fg = "#e5e5e5"
            h_bg = "#3a3a3a"
            h_fg = "#f2f2f2"
            h_active = "#4a4a4a"
            sel_bg = "#1f6aa5"
            sel_fg = "#ffffff"
            mod_fg = "#f5cba7"
            border = "#3a3a3a"
        else:
            bg = "#f9f9f9"
            fg = "#1a1a1a"
            h_bg = "#e3e3e3"
            h_fg = "#1a1a1a"
            h_active = "#d5d5d5"
            sel_bg = "#1f6aa5"
            sel_fg = "#ffffff"
            mod_fg = "#7e5109"
            border = "#cccccc"

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        tree_font, head_font = self._ensure_tree_fonts()
        scale = max(1.0, self._win_scaling)
        row_h = max(
            int(round(26 * scale)),
            tree_font.metrics("linespace") + int(round(10 * scale)),
        )
        style.configure(
            "Lab.Treeview",
            background=bg,
            fieldbackground=bg,
            foreground=fg,
            bordercolor=border,
            rowheight=row_h,
            font=tree_font,
        )
        style.map(
            "Lab.Treeview",
            background=[("selected", sel_bg)],
            foreground=[("selected", sel_fg)],
        )
        style.configure(
            "Lab.Treeview.Heading",
            background=h_bg,
            foreground=h_fg,
            bordercolor=border,
            relief="flat",
            padding=(6, 6),
            font=head_font,
        )
        style.map(
            "Lab.Treeview.Heading",
            background=[("active", h_active)],
        )
        if hasattr(self, "cue_tree"):
            pad = int(round(20 * scale))
            num_w = max(
                int(round(58 * scale)),
                tree_font.measure("• 9999") + pad,
                head_font.measure("N°") + pad,
            )
            time_w = max(
                int(round(98 * scale)),
                tree_font.measure("00:00:00,000") + pad,
                head_font.measure("Début") + pad,
            )
            self.cue_tree.column("num", width=num_w, minwidth=max(46, num_w - 8))
            self.cue_tree.column("start", width=time_w, minwidth=max(86, time_w - 8))
            self.cue_tree.column("end", width=time_w, minwidth=max(86, time_w - 8))
            self.cue_tree.tag_configure("modified", foreground=mod_fg)

    def _set_tabs_enabled(self, enabled: bool) -> None:
        seg = getattr(self.tabview, "_segmented_button", None)
        if seg is not None:
            try:
                seg.configure(state="normal" if enabled else "disabled")
            except Exception:
                pass

    def _apply_window_size_for_tab(self, tab_name: str) -> None:
        if self._closing:
            return
        if tab_name == TAB_EDITOR:
            target_w, target_h = self._editor_win_w, self._editor_win_h
        else:
            target_w, target_h = self._base_win_w, self._base_win_h
        self.geometry(f"{target_w}x{target_h}")
        wrap = max(520, target_w - 80)
        self.status_label.configure(wraplength=wrap)
        self.batch_status_label.configure(wraplength=wrap)

    def _on_tab_change(self) -> None:
        new_tab = self.tabview.get()
        if self._current_tab == TAB_EDITOR and new_tab != TAB_EDITOR:
            self._commit_current_edit()
        self._current_tab = new_tab
        self._apply_window_size_for_tab(new_tab)
        self._refresh_primary_btn_label()

    @staticmethod
    def _normalize_editor_text(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _format_preview_text(text: str) -> str:
        flat = re.sub(r"\s+", " ", text).strip()
        return flat if flat else "(vide)"

    def _set_editor_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.find_entry.configure(state=state)
        self.replace_entry.configure(state=state)
        self.match_case_chk.configure(state=state)
        self.find_next_btn.configure(state=state)
        self.replace_btn.configure(state=state)
        self.replace_all_btn.configure(state=state)
        self.editor_tgt_box.configure(state=state)
        self.prev_cue_btn.configure(state=state)
        self.next_cue_btn.configure(state=state)
        self.reset_cue_btn.configure(state=state)
        self.discard_draft_btn.configure(state=state)
        self.cue_tree.configure(selectmode="browse" if enabled else "none")

    def _format_draft_summary(self, draft: SubtitleDraft) -> str:
        vname = _short_name(draft.video_path.name, 48)
        if draft.bilingual_pair is not None:
            bottom_tag = "EN" if draft.bilingual_pair == BILINGUAL_EN_IT else "FR"
            return (
                f"Vidéo : {vname}  ·  {draft.source_lang} → {bottom_tag} / IT  ·  "
                f"MP4 incrusté ({draft.subtitle_style}, fond : {draft.labyrinthe_bg}, "
                f"taille : {draft.font_size_label})  ·  Piste IT conservée telle quelle"
            )
        if draft.output_mode == "MP4 incrusté":
            if draft.subtitle_style == STYLE_LABYRINTHE:
                style_info = (
                    f" ({draft.subtitle_style}, fond : {draft.labyrinthe_bg}, "
                    f"taille : {draft.font_size_label})"
                )
            else:
                style_info = f" ({draft.subtitle_style}, taille : {draft.font_size_label})"
        else:
            style_info = ""
        return (
            f"Vidéo : {vname}  ·  {draft.source_lang} → {draft.target_lang} "
            f"({draft.target_label})  ·  Sortie : {draft.output_mode}{style_info}"
        )

    def _load_draft(self, draft: SubtitleDraft, run_prefs: dict | None) -> None:
        self._apply_treeview_style()
        self._draft = draft
        self._draft_original_texts = [s.text for s in draft.primary_sentences]
        self._draft_run_prefs = run_prefs
        self._draft_dirty = False
        self._selected_idx = None
        self._last_hit_range = None

        self.editor_title_label.configure(
            text=f"Brouillon : {_short_name(draft.video_path.name, 52)}"
        )
        self.editor_params_label.configure(text=self._format_draft_summary(draft))
        self.editor_src_label.configure(
            text=f"Source ({draft.source_lang}) — lecture seule"
        )
        if draft.bilingual_pair is not None:
            bottom_tag = "EN" if draft.bilingual_pair == BILINGUAL_EN_IT else "FR"
            self.editor_tgt_label.configure(
                text=f"Traduction ({bottom_tag}) — modifiable (piste IT conservée)"
            )
        else:
            self.editor_tgt_label.configure(
                text=f"Traduction ({draft.target_label}) — modifiable"
            )

        for iid in self.cue_tree.get_children():
            self.cue_tree.delete(iid)

        for idx, sent in enumerate(draft.primary_sentences):
            self.cue_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    str(idx + 1),
                    format_srt_time(sent.start),
                    format_srt_time(sent.end),
                    self._format_preview_text(sent.text),
                ),
            )

        self.search_status_label.configure(
            text="Ctrl+F pour rechercher dans la traduction."
        )
        self._set_editor_enabled(True)
        self._update_editor_counts()
        if draft.primary_sentences:
            self._select_editor_row(0)

    def _clear_draft(self) -> None:
        self._draft = None
        self._draft_original_texts = []
        self._draft_run_prefs = None
        self._draft_dirty = False
        self._selected_idx = None
        self._last_hit_range = None

        self._loading_editor_row = True
        try:
            for iid in self.cue_tree.get_children():
                self.cue_tree.delete(iid)
            self.editor_src_box.configure(state="normal")
            self.editor_src_box.delete("1.0", "end")
            self.editor_src_box.configure(state="disabled")
            self.editor_tgt_box.configure(state="normal")
            self.editor_tgt_box.delete("1.0", "end")
            self.editor_tgt_box.configure(state="disabled")
        finally:
            self._loading_editor_row = False

        self.editor_title_label.configure(text="Aucun brouillon chargé")
        self.editor_count_label.configure(text="")
        self.editor_params_label.configure(
            text=(
                "Cochez « Modifier les sous-titres avant génération » dans l'onglet "
                "Paramètres puis lancez une vidéo unique."
            )
        )
        self.editor_src_label.configure(text="Source — lecture seule")
        self.editor_tgt_label.configure(text="Traduction — modifiable")
        self.search_status_label.configure(
            text="Ctrl+F pour rechercher dans la traduction."
        )
        self._set_editor_enabled(False)

    def _is_row_modified(self, idx: int) -> bool:
        if self._draft is None or idx < 0 or idx >= len(self._draft_original_texts):
            return False
        return (
            self._draft.primary_sentences[idx].text != self._draft_original_texts[idx]
        )

    def _recompute_dirty_count(self) -> int:
        if self._draft is None:
            self._draft_dirty = False
            return 0
        count = sum(
            1
            for i, sent in enumerate(self._draft.primary_sentences)
            if i < len(self._draft_original_texts)
            and sent.text != self._draft_original_texts[i]
        )
        self._draft_dirty = count > 0
        return count

    def _update_editor_counts(self) -> None:
        if self._draft is None:
            self.editor_count_label.configure(text="")
            return
        total = len(self._draft.primary_sentences)
        mod_count = self._recompute_dirty_count()
        self.editor_count_label.configure(
            text=f"{total} phrase{'s' if total > 1 else ''} · {mod_count} modifiée{'s' if mod_count > 1 else ''}"
        )

    def _update_tree_row(self, idx: int) -> None:
        if self._draft is None or idx < 0 or idx >= len(self._draft.primary_sentences):
            return
        sent = self._draft.primary_sentences[idx]
        modified = self._is_row_modified(idx)
        num_label = f"• {idx + 1}" if modified else str(idx + 1)
        tags = ("modified",) if modified else ()
        iid = str(idx)
        if self.cue_tree.exists(iid):
            self.cue_tree.item(
                iid,
                values=(
                    num_label,
                    format_srt_time(sent.start),
                    format_srt_time(sent.end),
                    self._format_preview_text(sent.text),
                ),
                tags=tags,
            )

    def _commit_current_edit(self) -> None:
        if (
            self._loading_editor_row
            or self._draft is None
            or self._selected_idx is None
            or self.is_running
        ):
            return
        idx = self._selected_idx
        if idx < 0 or idx >= len(self._draft.primary_sentences):
            return
        raw = self.editor_tgt_box.get("1.0", "end-1c")
        cleaned = self._normalize_editor_text(raw)
        if cleaned != self._draft.primary_sentences[idx].text:
            self._draft.primary_sentences[idx].text = cleaned
            self._last_hit_range = None
            self._update_tree_row(idx)
            self._update_editor_counts()

    def _load_editor_row(self, idx: int) -> None:
        if self._draft is None or idx < 0 or idx >= len(self._draft.primary_sentences):
            return
        self._loading_editor_row = True
        try:
            src_text = (
                self._draft.source_sentences[idx].text
                if idx < len(self._draft.source_sentences)
                else ""
            )
            tgt_text = self._draft.primary_sentences[idx].text

            self.editor_src_box.configure(state="normal")
            self.editor_src_box.delete("1.0", "end")
            self.editor_src_box.insert("1.0", src_text)
            self.editor_src_box.configure(state="disabled")

            self.editor_tgt_box.configure(state="normal")
            self.editor_tgt_box.delete("1.0", "end")
            self.editor_tgt_box.insert("1.0", tgt_text)
            self._clear_search_highlight()
            self._selected_idx = idx
        finally:
            self._loading_editor_row = False

    def _select_editor_row(self, idx: int) -> None:
        if self._draft is None or not self._draft.primary_sentences:
            return
        idx = max(0, min(len(self._draft.primary_sentences) - 1, idx))
        if self._selected_idx is not None and self._selected_idx != idx:
            self._commit_current_edit()
        iid = str(idx)
        self._loading_editor_row = True
        try:
            if self.cue_tree.exists(iid):
                self.cue_tree.selection_set(iid)
                self.cue_tree.focus(iid)
                self.cue_tree.see(iid)
        finally:
            self._loading_editor_row = False
        self._load_editor_row(idx)

    def _on_tree_select(self, _event=None) -> None:
        if self._loading_editor_row or self._draft is None or self.is_running:
            return
        sel = self.cue_tree.selection()
        if not sel:
            return
        try:
            new_idx = int(sel[0])
        except ValueError:
            return
        if new_idx == self._selected_idx:
            return
        self._commit_current_edit()
        self._last_hit_range = None
        self._load_editor_row(new_idx)

    def _on_editor_text_change(self, _event=None) -> None:
        if (
            self._loading_editor_row
            or self._draft is None
            or self._selected_idx is None
            or self.is_running
        ):
            return
        idx = self._selected_idx
        raw = self.editor_tgt_box.get("1.0", "end-1c")
        cleaned = self._normalize_editor_text(raw)
        if cleaned != self._draft.primary_sentences[idx].text:
            self._draft.primary_sentences[idx].text = cleaned
            self._last_hit_range = None
            self._clear_search_highlight()
            self._update_tree_row(idx)
            self._update_editor_counts()

    def _step_editor_row(self, delta: int) -> None:
        if self._draft is None or not self._draft.primary_sentences or self.is_running:
            return
        cur = self._selected_idx if self._selected_idx is not None else 0
        self._select_editor_row(cur + delta)

    def _reset_current_cue(self) -> None:
        if self._draft is None or self._selected_idx is None or self.is_running:
            return
        idx = self._selected_idx
        if idx < 0 or idx >= len(self._draft_original_texts):
            return
        self._draft.primary_sentences[idx].text = self._draft_original_texts[idx]
        self._last_hit_range = None
        self._load_editor_row(idx)
        self._update_tree_row(idx)
        self._update_editor_counts()
        self.search_status_label.configure(text=f"Phrase {idx + 1} rétablie.")

    def _on_discard_draft_click(self) -> None:
        if self._draft is None or self.is_running:
            return
        self._commit_current_edit()
        msg = (
            "Abandonner ce brouillon et vos modifications ?"
            if self._draft_dirty
            else "Abandonner ce brouillon sans générer le fichier final ?"
        )
        if not messagebox.askyesno("Abandonner le brouillon", msg, parent=self):
            return
        self._clear_draft()
        self.tabview.set(TAB_PARAMS)
        self._on_tab_change()
        self.progress.set(0.0)
        self.status_label.configure(text="Brouillon abandonné.")

    def _on_ctrl_f(self, _event=None):
        if (
            self._current_tab == TAB_EDITOR
            and self._draft is not None
            and not self.is_running
        ):
            self.find_entry.focus_set()
            self.find_entry.select_range(0, "end")
            return "break"
        return None

    def _clear_search_highlight(self) -> None:
        tb = getattr(self.editor_tgt_box, "_textbox", None)
        if tb is not None:
            try:
                tb.tag_remove("search_hit", "1.0", "end")
            except Exception:
                pass

    def _highlight_editor_range(self, start_c: int, end_c: int) -> None:
        tb = getattr(self.editor_tgt_box, "_textbox", None)
        if tb is None:
            return
        try:
            tb.tag_remove("search_hit", "1.0", "end")
            s_idx = f"1.0+{start_c}c"
            e_idx = f"1.0+{end_c}c"
            tb.tag_add("search_hit", s_idx, e_idx)
            tb.mark_set("insert", e_idx)
            tb.see(s_idx)
        except Exception:
            pass

    def _compile_search_pattern(self) -> re.Pattern[str] | None:
        needle = self.find_entry.get()
        if not needle:
            self.search_status_label.configure(text="Entrez un texte à rechercher.")
            return None
        flags = 0 if self.match_case_var.get() else re.IGNORECASE
        return re.compile(re.escape(needle), flags)

    def _find_next(self, after_replace: bool = False) -> bool:
        if self._draft is None or not self._draft.primary_sentences or self.is_running:
            return False
        pattern = self._compile_search_pattern()
        if pattern is None:
            return False

        self._commit_current_edit()
        sentences = self._draft.primary_sentences
        n = len(sentences)
        cur_idx = self._selected_idx if self._selected_idx is not None else 0
        start_pos = (
            self._last_hit_range[2]
            if (self._last_hit_range is not None and self._last_hit_range[0] == cur_idx)
            else 0
        )

        found: tuple[int, int, int, bool] | None = None
        for offset in range(n + 1):
            if offset == 0:
                m = pattern.search(sentences[cur_idx].text, start_pos)
                if m is not None:
                    found = (cur_idx, m.start(), m.end(), False)
                    break
            elif offset < n:
                idx = (cur_idx + offset) % n
                m = pattern.search(sentences[idx].text)
                if m is not None:
                    found = (idx, m.start(), m.end(), idx < cur_idx)
                    break
            elif start_pos > 0:
                m = pattern.search(sentences[cur_idx].text, 0, start_pos)
                if m is not None:
                    found = (cur_idx, m.start(), m.end(), True)
                    break

        if found is None:
            self._last_hit_range = None
            self._clear_search_highlight()
            self.search_status_label.configure(
                text=(
                    "1 remplacement effectué (aucune autre occurrence)."
                    if after_replace
                    else f"Aucune occurrence pour « {self.find_entry.get()} »."
                )
            )
            return False

        hit_idx, start_c, end_c, wrapped = found
        self._select_editor_row(hit_idx)
        if self.editor_tgt_box.get("1.0", "end-1c") != sentences[hit_idx].text:
            self._load_editor_row(hit_idx)
        self._highlight_editor_range(start_c, end_c)
        self._last_hit_range = (hit_idx, start_c, end_c)

        wrap_note = " (retour au début)" if wrapped else ""
        prefix = "1 remplacement effectué → " if after_replace else ""
        self.search_status_label.configure(
            text=f"{prefix}Phrase {hit_idx + 1} / {n}{wrap_note}."
        )
        return True

    def _replace_current(self) -> None:
        if self._draft is None or not self._draft.primary_sentences or self.is_running:
            return
        pattern = self._compile_search_pattern()
        if pattern is None:
            return

        self._commit_current_edit()
        if self._last_hit_range is None or self._last_hit_range[0] != self._selected_idx:
            self._find_next()
            return

        hit_idx, start_c, end_c = self._last_hit_range
        sent_text = self._draft.primary_sentences[hit_idx].text
        if pattern.fullmatch(sent_text[start_c:end_c]) is None:
            self._find_next()
            return

        repl = self.replace_entry.get()
        prefix_norm = re.sub(r"\s+", " ", sent_text[:start_c] + repl).lstrip()
        new_text = self._normalize_editor_text(
            sent_text[:start_c] + repl + sent_text[end_c:]
        )
        next_from = min(len(new_text), len(prefix_norm))

        self._draft.primary_sentences[hit_idx].text = new_text
        self._update_tree_row(hit_idx)
        self._load_editor_row(hit_idx)
        self._update_editor_counts()
        self._last_hit_range = (hit_idx, next_from, next_from)
        self._find_next(after_replace=True)

    def _replace_all(self) -> None:
        if self._draft is None or not self._draft.primary_sentences or self.is_running:
            return
        pattern = self._compile_search_pattern()
        if pattern is None:
            return

        self._commit_current_edit()
        repl = self.replace_entry.get()
        total_hits = 0
        changed_rows = 0

        for idx, sent in enumerate(self._draft.primary_sentences):
            new_raw, count = pattern.subn(lambda _m: repl, sent.text)
            if count > 0:
                new_text = self._normalize_editor_text(new_raw)
                sent.text = new_text
                self._update_tree_row(idx)
                total_hits += count
                changed_rows += 1

        self._last_hit_range = None
        if self._selected_idx is not None:
            self._load_editor_row(self._selected_idx)
        self._update_editor_counts()

        if total_hits > 0:
            self.search_status_label.configure(
                text=f"{total_hits} remplacement(s) dans {changed_rows} phrase(s)."
            )
        else:
            self.search_status_label.configure(
                text=f"Aucune occurrence pour « {self.find_entry.get()} »."
            )

    def _register_window_drop_zone(self) -> None:
        if not self._dnd_enabled or DND_FILES is None:
            return
        try:
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<DragEnter>>", self._on_drag_enter)
            self.dnd_bind("<<DragLeave>>", self._on_drag_leave)
            self.dnd_bind("<<Drop>>", self._on_drop_file)
        except Exception:
            log_error("Enregistrement zone glisser-déposer", traceback.format_exc())
            self._dnd_enabled = False

    def _reset_drop_zone_style(self) -> None:
        self.file_row.configure(
            border_color=self._default_drop_border,
            fg_color=self._default_drop_fg,
        )

    def _on_drag_enter(self, event):
        if not self.is_running:
            self.file_row.configure(
                border_color=("#1f6aa5", "#3B8ED0"),
                fg_color=("gray88", "gray20"),
            )
        return getattr(event, "action", None)

    def _on_drag_leave(self, _event) -> None:
        self._reset_drop_zone_style()

    @staticmethod
    def _parse_dropped_path(raw: str) -> Path | None:
        cleaned = raw.strip()
        if cleaned.startswith("{") and cleaned.endswith("}"):
            cleaned = cleaned[1:-1]
        if cleaned.startswith("file://"):
            parsed = urlparse(cleaned)
            path_str = unquote(parsed.path)
            if (
                sys.platform == "win32"
                and path_str.startswith("/")
                and len(path_str) > 2
                and path_str[2] == ":"
            ):
                path_str = path_str[1:]
            return Path(path_str)
        return Path(cleaned) if cleaned else None

    def _on_drop_file(self, event):
        self._reset_drop_zone_style()
        if self.is_running:
            return getattr(event, "action", None)

        raw_data = getattr(event, "data", "") or ""
        try:
            raw_paths = self.tk.splitlist(raw_data)
        except Exception:
            raw_paths = (raw_data,)

        if not raw_paths:
            return getattr(event, "action", None)

        candidate = self._parse_dropped_path(str(raw_paths[0]))
        if (
            candidate is not None
            and candidate.is_file()
            and candidate.suffix.lower() in VIDEO_EXTENSIONS
        ):
            self._preload_video(
                candidate,
                "Vidéo déposée. Cliquez sur « Traduire les sous-titres ».",
            )
        else:
            self.status_label.configure(
                text=(
                    "Fichier non pris en charge : déposez une vidéo "
                    "(.mp4, .mkv, .webm, .mov, .avi, .m4v, .flv, .wmv) "
                    "ou utilisez « Choisir un dossier… »."
                )
            )
        return getattr(event, "action", None)

    def _on_bilingual_mode_change(self, selected: str) -> None:
        if self.is_running:
            return
        if selected in BILINGUAL_MODE_TO_PAIR:
            if self._saved_normal_settings is None:
                self._saved_normal_settings = (
                    self.tgt_var.get(),
                    self.mode_var.get(),
                    self.style_var.get(),
                )
            self.tgt_var.set("Anglais" if selected == MODE_EN_IT else "Français")
            self.mode_var.set("MP4 incrusté")
            self.style_var.set(STYLE_LABYRINTHE)
        else:
            if self._saved_normal_settings is not None:
                prev_tgt, prev_mode, prev_style = self._saved_normal_settings
                self.tgt_var.set(prev_tgt)
                self.mode_var.set(prev_mode)
                self.style_var.set(prev_style)
                self._saved_normal_settings = None
        self._apply_mode_ui_state()

    def _apply_mode_ui_state(self) -> None:
        if self.is_running:
            return
        selected = self.bilingual_mode_var.get()
        if selected in BILINGUAL_MODE_TO_PAIR:
            self.tgt_menu.configure(state="disabled")
            self.tgt_label.configure(text_color=("gray55", "gray45"))
            self.mode_seg.configure(state="disabled")
            self.mode_label.configure(text_color=("gray55", "gray45"))
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))
            self.lab_bg_menu.configure(state="normal")
            self.lab_bg_label.configure(text_color=("gray10", "gray90"))
            self.font_size_menu.configure(state="normal")
            self.font_size_label.configure(text_color=("gray10", "gray90"))
            bottom_tag = "EN" if selected == MODE_EN_IT else "FR"
            self.bilingual_note_label.configure(
                text=f"{bottom_tag} (Labyrinthe) en bas · IT (Classique blanc, discret) en haut · MP4 seul (sans .srt)"
            )
            self._refresh_subtitle_preview()
        else:
            self.tgt_menu.configure(state="normal")
            self.tgt_label.configure(text_color=("gray10", "gray90"))
            self.mode_seg.configure(state="normal")
            self.mode_label.configure(text_color=("gray10", "gray90"))
            self.bilingual_note_label.configure(text="")
            self._on_mode_change(self.mode_var.get())

    def _on_engine_or_vad_change(self, _value: str) -> None:
        self._refresh_engine_vad_note()

    def _refresh_engine_vad_note(self) -> None:
        engine = self.engine_var.get()
        vad = self.vad_var.get()
        if engine == ENGINE_NLLB_600M:
            eng_txt = "NLLB-200 600M (~580 Mo au 1er usage, rapide, non commercial)"
        elif engine == ENGINE_NLLB_1_3B:
            eng_txt = "NLLB-200 1.3B (~1,4 Go au 1er usage, plus fin, non commercial)"
        else:
            eng_txt = "Argos (léger et rapide)"

        if vad == VAD_OFF:
            vad_txt = "VAD coupé (garde tout ; parasites possibles sur silences)"
        elif vad == VAD_SOFT:
            vad_txt = "VAD doux (voix faibles / musique)"
        elif vad == VAD_STRICT:
            vad_txt = "VAD strict (coupe le bruit fort)"
        else:
            vad_txt = "VAD équilibré"

        self.engine_vad_note_label.configure(text=f"{eng_txt} · {vad_txt}")

    def _on_mode_change(self, selected_mode: str) -> None:
        if self.is_running or self.bilingual_mode_var.get() in BILINGUAL_MODE_TO_PAIR:
            return
        if selected_mode == "MP4 incrusté":
            self.style_menu.configure(state="normal")
            self.style_label.configure(text_color=("gray10", "gray90"))
            self.font_size_menu.configure(state="normal")
            self.font_size_label.configure(text_color=("gray10", "gray90"))
            if self.style_var.get() == STYLE_LABYRINTHE:
                self.lab_bg_menu.configure(state="normal")
                self.lab_bg_label.configure(text_color=("gray10", "gray90"))
            else:
                self.lab_bg_menu.configure(state="disabled")
                self.lab_bg_label.configure(text_color=("gray55", "gray45"))
        else:
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))
            self.lab_bg_menu.configure(state="disabled")
            self.lab_bg_label.configure(text_color=("gray55", "gray45"))
            self.font_size_menu.configure(state="disabled")
            self.font_size_label.configure(text_color=("gray55", "gray45"))
        self._refresh_subtitle_preview()

    def _on_style_change(self, _selected_style: str) -> None:
        if self.is_running:
            return
        self._on_mode_change(self.mode_var.get())

    def _on_appearance_change(self, _value: str) -> None:
        self._refresh_subtitle_preview()
        _save_style_prefs(self.lab_bg_var.get(), self.font_size_var.get())

    def _refresh_subtitle_preview(self) -> None:
        size_label = self.font_size_var.get()
        ref = SUBTITLE_FONT_SIZES.get(size_label, 18)
        preview_pt = {14: 10, 16: 11, 18: 12, 21: 13, 24: 14}.get(ref, 12)
        is_bilingual = self.bilingual_mode_var.get() in BILINGUAL_MODE_TO_PAIR
        use_lab_colors = is_bilingual or self.style_var.get() == STYLE_LABYRINTHE
        if use_lab_colors:
            bg_hex, fg_hex = LABYRINTHE_BG_COLORS.get(
                self.lab_bg_var.get(),
                LABYRINTHE_BG_COLORS[LABYRINTHE_BG_DEFAULT],
            )
            self.subtitle_preview.configure(
                text="Aperçu",
                fg_color=f"#{bg_hex}",
                text_color=f"#{fg_hex}",
                font=ctk.CTkFont(size=preview_pt, weight="bold"),
            )
        else:
            self.subtitle_preview.configure(
                text="Aperçu",
                fg_color="#1c1c1c",
                text_color="#FFFFFF",
                font=ctk.CTkFont(size=preview_pt, weight="bold"),
            )

    def _apply_batch_options_state(self) -> None:
        is_folder = self.folder_path is not None
        state = "normal" if (is_folder and not self.is_running) else "disabled"
        self.subdir_chk.configure(state=state)
        self.skip_existing_chk.configure(state=state)

        if is_folder:
            self.edit_before_render_var.set(False)
            self.edit_before_render_chk.configure(state="disabled")
            self.edit_opt_note_label.configure(
                text=(
                    "Désactivé en mode lot (dossier sélectionné). "
                    "Choisissez une vidéo unique pour éditer les sous-titres."
                )
            )
        elif not self.is_running:
            self.edit_before_render_chk.configure(state="normal")
            self.edit_opt_note_label.configure(
                text="Décochée par défaut. Ouvre l'onglet Éditeur après la traduction avant l'export final."
            )
        else:
            self.edit_before_render_chk.configure(state="disabled")

        if not self.is_running and not is_folder:
            self.batch_progress.set(0.0)
            self.batch_status_label.configure(
                text="Lot : mode vidéo unique",
                text_color=("gray45", "gray60"),
            )

    def _refresh_primary_btn_label(self) -> None:
        if self.is_running:
            return
        if self._current_tab == TAB_EDITOR:
            btn_state = "normal" if self._draft is not None else "disabled"
            self.run_btn.configure(
                state=btn_state,
                text="Générer le fichier final",
                fg_color=("#1f8b4c", "#239b56"),
                hover_color=("#186f3c", "#1d8348"),
            )
            return

        if self.folder_path is not None:
            n = len(self.folder_videos)
            label = (
                f"Traduire le dossier ({n} vidéo{'s' if n > 1 else ''})"
                if n > 0
                else "Traduire le dossier"
            )
        elif self.edit_before_render_var.get():
            label = "Traduire puis éditer"
        else:
            label = "Traduire les sous-titres"
        self.run_btn.configure(
            state="normal",
            text=label,
            fg_color=("#1f8b4c", "#239b56"),
            hover_color=("#186f3c", "#1d8348"),
        )

    def _get_initial_dir(self) -> Path | None:
        if self.last_dir is not None and self.last_dir.is_dir():
            return self.last_dir
        return None

    def _save_last_dir(self, folder: Path) -> None:
        try:
            resolved = folder.resolve()
            if not resolved.is_dir():
                return
            self.last_dir = resolved
            with _SETTINGS_LOCK:
                settings = _load_settings()
                settings["last_dir"] = str(resolved)
                _save_settings(settings)
        except Exception:
            pass

    def _choose_video(self) -> None:
        dialog_kwargs: dict = {
            "title": "Choisir une vidéo",
            "filetypes": [
                ("Vidéos", "*.mp4 *.mkv *.avi *.mov *.webm *.wmv *.m4v *.flv"),
                ("Tous les fichiers", "*.*"),
            ],
        }
        if (init_dir := self._get_initial_dir()) is not None:
            dialog_kwargs["initialdir"] = str(init_dir)
        path_str = filedialog.askopenfilename(**dialog_kwargs)
        if not path_str:
            return
        self._preload_video(
            Path(path_str),
            "Vidéo prête. Cliquez sur « Traduire les sous-titres ».",
        )

    def _preload_video(self, path: Path, status_text: str | None = None) -> None:
        self.folder_path = None
        self.folder_videos = []
        self.folder_excluded_count = 0
        self.video_path = path.resolve()
        self._save_last_dir(self.video_path.parent)

        self.file_label.configure(
            text=_short_name(self.video_path.name, 52),
            text_color=("gray10", "gray95"),
        )
        if self._dnd_enabled:
            self.drop_hint_label.configure(
                text="Glissez-déposez une autre vidéo pour remplacer, ou choisissez un dossier"
            )
        self.status_label.configure(
            text=status_text
            or "Vidéo chargée depuis le Téléchargeur. Cliquez sur « Traduire les sous-titres »."
        )
        self.open_btn.configure(text="Ouvrir le dossier du fichier")
        self._apply_batch_options_state()
        self._refresh_primary_btn_label()

    def _choose_folder(self) -> None:
        dialog_kwargs: dict = {
            "title": "Choisir un dossier contenant des vidéos",
        }
        if (init_dir := self._get_initial_dir()) is not None:
            dialog_kwargs["initialdir"] = str(init_dir)
        path_str = filedialog.askdirectory(**dialog_kwargs)
        if not path_str:
            return
        folder = Path(path_str).resolve()
        self._save_last_dir(folder)
        videos, excluded = list_folder_videos(folder)

        self.video_path = None
        self.folder_path = folder
        self.folder_videos = videos
        self.folder_excluded_count = excluded

        suffix_excl = (
            f" ({excluded} sortie{'s' if excluded > 1 else ''} exclue{'s' if excluded > 1 else ''})"
            if excluded > 0
            else ""
        )
        self.file_label.configure(
            text=f"Dossier : {_short_name(folder.name, 38)} — {len(videos)} vidéo(s){suffix_excl}",
            text_color=("gray10", "gray95") if videos else ("#b03a2e", "#ec7063"),
        )
        self.drop_hint_label.configure(
            text=f"Chemin : {_short_name(str(folder), 64)} (premier niveau uniquement)"
        )
        self.progress.set(0.0)
        self.batch_progress.set(0.0)

        if videos:
            self.status_label.configure(
                text="Dossier prêt. Vérifiez les options puis lancez la traduction du lot."
            )
            self.batch_status_label.configure(
                text=f"Lot : {len(videos)} vidéo(s) en attente.",
                text_color=("gray25", "gray80"),
            )
        else:
            self.status_label.configure(
                text="Aucune vidéo source trouvée au premier niveau de ce dossier."
            )
            self.batch_status_label.configure(
                text="Lot : 0 vidéo à traiter.",
                text_color=("gray45", "gray60"),
            )

        self.open_btn.configure(text="Ouvrir le dossier de sortie")
        self._apply_batch_options_state()
        self._refresh_primary_btn_label()

    def _set_controls_state(self, running: bool, is_batch: bool = False) -> None:
        state = "disabled" if running else "normal"
        self.pick_btn.configure(state=state)
        self.pick_folder_btn.configure(state=state)
        self.src_menu.configure(state=state)
        self.qual_menu.configure(state=state)
        self.engine_menu.configure(state=state)
        self.vad_menu.configure(state=state)
        self.bilingual_seg.configure(state=state)

        self.graceful_stop_btn.pack_forget()
        self.run_btn.pack_forget()

        if running:
            self._reset_drop_zone_style()
            self.tgt_menu.configure(state="disabled")
            self.tgt_label.configure(text_color=("gray55", "gray45"))
            self.mode_seg.configure(state="disabled")
            self.mode_label.configure(text_color=("gray55", "gray45"))
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))
            self.lab_bg_menu.configure(state="disabled")
            self.lab_bg_label.configure(text_color=("gray55", "gray45"))
            self.font_size_menu.configure(state="disabled")
            self.font_size_label.configure(text_color=("gray55", "gray45"))
            self.subdir_chk.configure(state="disabled")
            self.skip_existing_chk.configure(state="disabled")
            self.edit_before_render_chk.configure(state="disabled")
            self._set_editor_enabled(False)
            self._set_tabs_enabled(False)

            if is_batch:
                self.graceful_stop_btn.configure(
                    state="normal",
                    text="Finir en cours puis arrêter",
                )
                self.graceful_stop_btn.pack(
                    side="left", fill="x", expand=True, padx=(0, 8)
                )
                self.run_btn.configure(
                    state="normal",
                    text="Annuler immédiatement",
                    fg_color=("#b03a2e", "#c0392b"),
                    hover_color=("#922b21", "#a93226"),
                )
                self.run_btn.pack(side="left", fill="x", expand=True)
            else:
                self.run_btn.configure(
                    state="normal",
                    text="Annuler le traitement",
                    fg_color=("#b03a2e", "#c0392b"),
                    hover_color=("#922b21", "#a93226"),
                )
                self.run_btn.pack(side="left", fill="x", expand=True)
        else:
            self.run_btn.pack(side="left", fill="x", expand=True)
            self._set_tabs_enabled(True)
            self._set_editor_enabled(self._draft is not None)
            self._apply_mode_ui_state()
            self._apply_batch_options_state()
            self._refresh_primary_btn_label()

    def _on_graceful_stop_click(self) -> None:
        if not self.is_running or not self._is_batch_running:
            return
        self.graceful_stop_event.set()
        self.graceful_stop_btn.configure(
            state="disabled",
            text="Arrêt après cette vidéo…",
        )
        self.batch_status_label.configure(
            text="Arrêt propre demandé : fin de la vidéo en cours avant de stopper le lot."
        )

    def _on_quit_click(self) -> None:
        if self._closing:
            return
        if self.is_running:
            confirm = messagebox.askyesno(
                "Quitter",
                "Une traduction est en cours.\n"
                "Arrêter immédiatement le traitement et quitter le traducteur ?",
                parent=self,
            )
            if not confirm:
                return
        elif self._draft is not None:
            self._commit_current_edit()
            msg = (
                "Vous avez des modifications non générées dans l'onglet Éditeur.\n"
                "Quitter sans générer le fichier final ?"
                if self._draft_dirty
                else "Un brouillon de sous-titres est ouvert dans l'onglet Éditeur.\n"
                "Quitter sans générer le fichier final ?"
            )
            if not messagebox.askyesno("Quitter", msg, parent=self):
                return

        self._closing = True
        self.cancel_event.set()
        self.graceful_stop_event.set()
        try:
            self.quit_btn.configure(state="disabled", text="Fermeture…")
        except Exception:
            pass
        try:
            if self.is_running:
                self.run_btn.configure(state="disabled", text="Arrêt en cours…")
        except Exception:
            pass

        worker = self._worker_thread
        if worker is not None and worker.is_alive():
            self._wait_worker_then_exit(remaining_checks=30)
        else:
            self._finish_quit()

    def _wait_worker_then_exit(self, remaining_checks: int) -> None:
        worker = self._worker_thread
        if worker is not None and worker.is_alive() and remaining_checks > 0:
            self.after(100, lambda: self._wait_worker_then_exit(remaining_checks - 1))
            return
        self._finish_quit()

    def _clear_runtime_refs(self) -> None:
        try:
            while True:
                self.msg_queue.get_nowait()
        except Exception:
            pass
        self.last_output = None
        self._worker_thread = None
        self._draft = None
        self._draft_original_texts = []
        self._draft_run_prefs = None

    def _finish_quit(self) -> None:
        worker = self._worker_thread
        worker_still_alive = worker is not None and worker.is_alive()
        _terminate_child_ffmpeg()
        self._clear_runtime_refs()
        gc.collect()
        try:
            self.quit()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass
        gc.collect()
        if worker_still_alive:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(0)

    def _on_primary_click(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.graceful_stop_event.set()
            self.run_btn.configure(state="disabled", text="Annulation en cours…")
            if self._is_batch_running:
                self.graceful_stop_btn.configure(state="disabled")
            self.status_label.configure(text="Annulation demandée, patientez…")
            return

        if self._current_tab == TAB_EDITOR:
            self._start_render()
            return

        if self._draft is not None:
            confirm = messagebox.askyesno(
                "Brouillon en attente",
                "Un brouillon de sous-titres est ouvert dans l'onglet Éditeur.\n"
                "Lancer un nouveau traitement et abandonner ce brouillon ?",
                parent=self,
            )
            if not confirm:
                return
            self._clear_draft()

        if self.folder_path is not None:
            self._start_batch()
        elif self.edit_before_render_var.get():
            self._start_prepare()
        else:
            self._start_translation()

    def _validate_prerequisites(self, mode: str, style: str) -> bool:
        if mode in ("MKV activable", "MP4 incrusté") and not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "Le mode sélectionné nécessite ffmpeg.exe dans le dossier du logiciel "
                "(ou dans le PATH système).\n\n"
                "Utilisez « Fichier .srt » si vous ne voulez pas installer FFmpeg.",
            )
            return False

        if mode == "MP4 incrusté" and style == STYLE_LABYRINTHE:
            if find_font(LABYRINTHE_FONT_FILE) is None:
                messagebox.showerror(
                    "Police manquante",
                    f"Le fichier fonts/{LABYRINTHE_FONT_FILE} est introuvable.\n\n"
                    "Placez-le dans le dossier fonts/ ou choisissez « Classique blanc ».",
                )
                return False
        return True

    def _current_run_params(
        self,
    ) -> tuple[str, str, str, str, str, str | None, str, str, str, str]:
        bilingual_pair = BILINGUAL_MODE_TO_PAIR.get(self.bilingual_mode_var.get())
        is_bilingual = bilingual_pair is not None
        mode = "MP4 incrusté" if is_bilingual else self.mode_var.get()
        style = STYLE_LABYRINTHE if is_bilingual else self.style_var.get()
        if bilingual_pair == BILINGUAL_EN_IT:
            target = "Anglais"
        elif bilingual_pair == BILINGUAL_FR_IT:
            target = "Français"
        else:
            target = self.tgt_var.get()
        return (
            self.src_var.get(),
            target,
            self.qual_var.get(),
            mode,
            style,
            bilingual_pair,
            self.engine_var.get(),
            self.vad_var.get(),
            self.lab_bg_var.get(),
            self.font_size_var.get(),
        )

    def _snapshot_run_prefs(
        self,
        bilingual_pair: str | None,
        target: str,
        qual_label: str,
        mode: str,
        style: str,
        translation_engine: str,
        noise_reduction: str,
        lab_bg: str = LABYRINTHE_BG_DEFAULT,
        font_size: str = DEFAULT_FONT_SIZE_LABEL,
    ) -> dict:
        return {
            "qual": qual_label,
            "engine": translation_engine,
            "vad": noise_reduction,
            "subdir": bool(self.subdir_var.get()),
            "skip_existing": bool(self.skip_existing_var.get()),
            "save_normal": bilingual_pair is None,
            "tgt": target,
            "output_mode": mode,
            "style": style,
            "lab_bg": lab_bg,
            "font_size": font_size,
        }

    def _start_translation(self) -> None:
        if not self.video_path:
            messagebox.showwarning(
                "Aucune sélection",
                "Sélectionnez d'abord une vidéo ou un dossier.",
            )
            return

        (
            src_label,
            target,
            qual_label,
            mode,
            style,
            bilingual_pair,
            translation_engine,
            noise_reduction,
            lab_bg,
            font_size,
        ) = self._current_run_params()
        if not self._validate_prerequisites(mode, style):
            return

        self.is_running = True
        self._is_batch_running = False
        self.cancel_event.clear()
        self.graceful_stop_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_controls_state(running=True, is_batch=False)
        self.progress.set(0.01)
        self.batch_progress.set(0.0)
        self.status_label.configure(text="Démarrage…")
        self.batch_status_label.configure(
            text="Lot : mode vidéo unique",
            text_color=("gray45", "gray60"),
        )

        run_prefs = self._snapshot_run_prefs(
            bilingual_pair=bilingual_pair,
            target=target,
            qual_label=qual_label,
            mode=mode,
            style=style,
            translation_engine=translation_engine,
            noise_reduction=noise_reduction,
            lab_bg=lab_bg,
            font_size=font_size,
        )

        thread = threading.Thread(
            target=self._worker_single,
            args=(
                self.video_path,
                src_label,
                target,
                qual_label,
                mode,
                style,
                bilingual_pair,
                translation_engine,
                noise_reduction,
                run_prefs,
                lab_bg,
                font_size,
            ),
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    def _start_prepare(self) -> None:
        if not self.video_path:
            messagebox.showwarning(
                "Aucune sélection",
                "Sélectionnez d'abord une vidéo ou un dossier.",
            )
            return

        (
            src_label,
            target,
            qual_label,
            mode,
            style,
            bilingual_pair,
            translation_engine,
            noise_reduction,
            lab_bg,
            font_size,
        ) = self._current_run_params()
        if not self._validate_prerequisites(mode, style):
            return

        self.is_running = True
        self._is_batch_running = False
        self.cancel_event.clear()
        self.graceful_stop_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_controls_state(running=True, is_batch=False)
        self.progress.set(0.01)
        self.batch_progress.set(0.0)
        self.status_label.configure(text="Préparation des sous-titres pour édition…")
        self.batch_status_label.configure(
            text="Lot : mode vidéo unique (édition)",
            text_color=("gray45", "gray60"),
        )

        run_prefs = self._snapshot_run_prefs(
            bilingual_pair=bilingual_pair,
            target=target,
            qual_label=qual_label,
            mode=mode,
            style=style,
            translation_engine=translation_engine,
            noise_reduction=noise_reduction,
            lab_bg=lab_bg,
            font_size=font_size,
        )

        thread = threading.Thread(
            target=self._worker_prepare,
            args=(
                self.video_path,
                src_label,
                target,
                qual_label,
                mode,
                style,
                bilingual_pair,
                translation_engine,
                noise_reduction,
                run_prefs,
                lab_bg,
                font_size,
            ),
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    def _worker_prepare(
        self,
        video_path: Path,
        src_label: str,
        tgt_label: str,
        qual_label: str,
        mode: str,
        style: str,
        bilingual_pair: str | None,
        translation_engine: str,
        noise_reduction: str,
        run_prefs: dict | None = None,
        lab_bg: str = LABYRINTHE_BG_DEFAULT,
        font_size: str = DEFAULT_FONT_SIZE_LABEL,
    ) -> None:
        try:
            draft = prepare_subtitles(
                video_path=video_path,
                source_label=src_label,
                target_label=tgt_label,
                quality_label=qual_label,
                output_mode=mode,
                subtitle_style=style,
                progress_cb=lambda frac, msg: self.msg_queue.put(
                    ("progress", frac, msg)
                ),
                cancel_event=self.cancel_event,
                bilingual_pair=bilingual_pair,
                translation_engine=translation_engine,
                noise_reduction=noise_reduction,
                labyrinthe_bg=lab_bg,
                font_size_label=font_size,
            )
            gc.collect()
            self.msg_queue.put(("prepare_done", draft, run_prefs))
        except CancelledError:
            gc.collect()
            self.msg_queue.put(("cancelled",))
        except Exception as exc:
            gc.collect()
            log_error("Erreur préparation sous-titres", traceback.format_exc())
            self.msg_queue.put(("error", str(exc)))

    def _start_render(self) -> None:
        if self._draft is None:
            return
        self._commit_current_edit()
        if not any(s.text.strip() for s in self._draft.primary_sentences):
            messagebox.showwarning(
                "Sous-titres vides",
                "Toutes les phrases sont vides. Conservez ou saisissez au moins "
                "une réplique avant de générer le fichier.",
                parent=self,
            )
            return
        if not self._validate_prerequisites(
            self._draft.output_mode, self._draft.subtitle_style
        ):
            return

        self.is_running = True
        self._is_batch_running = False
        self.cancel_event.clear()
        self.graceful_stop_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_controls_state(running=True, is_batch=False)
        self.progress.set(0.01)
        self.status_label.configure(text="Génération du fichier final…")

        thread = threading.Thread(
            target=self._worker_render,
            args=(self._draft, self._draft_run_prefs),
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    def _worker_render(
        self,
        draft: SubtitleDraft,
        run_prefs: dict | None = None,
    ) -> None:
        try:
            result = render_subtitles(
                draft=draft,
                progress_cb=lambda frac, msg: self.msg_queue.put(
                    ("progress", frac, msg)
                ),
                cancel_event=self.cancel_event,
            )
            if run_prefs is not None:
                _save_run_prefs(run_prefs)
            self.msg_queue.put(("render_done", result))
        except CancelledError:
            self.msg_queue.put(("cancelled_render",))
        except Exception as exc:
            log_error("Erreur génération depuis éditeur", traceback.format_exc())
            self.msg_queue.put(("error_render", str(exc)))

    def _start_batch(self) -> None:
        if self.folder_path is None:
            return
        videos, excluded = list_folder_videos(self.folder_path)
        self.folder_videos = videos
        self.folder_excluded_count = excluded
        if not videos:
            messagebox.showwarning(
                "Dossier vide",
                "Aucune vidéo source à traduire au premier niveau de ce dossier.",
            )
            self._refresh_primary_btn_label()
            return

        (
            src_label,
            target,
            qual_label,
            mode,
            style,
            bilingual_pair,
            translation_engine,
            noise_reduction,
            lab_bg,
            font_size,
        ) = self._current_run_params()
        if not self._validate_prerequisites(mode, style):
            return

        output_dir = (
            self.folder_path / BATCH_SUBDIR_NAME
            if self.subdir_var.get()
            else self.folder_path
        )
        skip_existing = bool(self.skip_existing_var.get())

        self.is_running = True
        self._is_batch_running = True
        self.cancel_event.clear()
        self.graceful_stop_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_controls_state(running=True, is_batch=True)
        self.progress.set(0.01)
        self.batch_progress.set(0.0)
        self.status_label.configure(text="Préparation du lot…")
        self.batch_status_label.configure(
            text=f"Lot : analyse de {len(videos)} vidéo(s)…",
            text_color=("gray25", "gray80"),
        )

        run_prefs = self._snapshot_run_prefs(
            bilingual_pair=bilingual_pair,
            target=target,
            qual_label=qual_label,
            mode=mode,
            style=style,
            translation_engine=translation_engine,
            noise_reduction=noise_reduction,
            lab_bg=lab_bg,
            font_size=font_size,
        )

        thread = threading.Thread(
            target=self._worker_batch,
            args=(
                self.folder_path,
                videos,
                output_dir,
                skip_existing,
                src_label,
                target,
                qual_label,
                mode,
                style,
                bilingual_pair,
                translation_engine,
                noise_reduction,
                run_prefs,
                lab_bg,
                font_size,
            ),
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    def _worker_single(
        self,
        video_path: Path,
        src_label: str,
        tgt_label: str,
        qual_label: str,
        mode: str,
        style: str,
        bilingual_pair: str | None,
        translation_engine: str,
        noise_reduction: str,
        run_prefs: dict | None = None,
        lab_bg: str = LABYRINTHE_BG_DEFAULT,
        font_size: str = DEFAULT_FONT_SIZE_LABEL,
    ) -> None:
        try:
            result = process_video(
                video_path=video_path,
                source_label=src_label,
                target_label=tgt_label,
                quality_label=qual_label,
                output_mode=mode,
                subtitle_style=style,
                progress_cb=lambda frac, msg: self.msg_queue.put(
                    ("progress", frac, msg)
                ),
                cancel_event=self.cancel_event,
                bilingual_pair=bilingual_pair,
                translation_engine=translation_engine,
                noise_reduction=noise_reduction,
                labyrinthe_bg=lab_bg,
                font_size_label=font_size,
            )
            if run_prefs is not None:
                _save_run_prefs(run_prefs)
            self.msg_queue.put(("done", result))
        except CancelledError:
            self.msg_queue.put(("cancelled",))
        except Exception as exc:
            log_error("Erreur traitement vidéo", traceback.format_exc())
            self.msg_queue.put(("error", str(exc)))

    def _worker_batch(
        self,
        folder_path: Path,
        videos: list[Path],
        output_dir: Path,
        skip_existing: bool,
        src_label: str,
        tgt_label: str,
        qual_label: str,
        mode: str,
        style: str,
        bilingual_pair: str | None,
        translation_engine: str,
        noise_reduction: str,
        run_prefs: dict | None = None,
        lab_bg: str = LABYRINTHE_BG_DEFAULT,
        font_size: str = DEFAULT_FONT_SIZE_LABEL,
    ) -> None:
        succeeded: list[ProcessResult] = []
        skipped: list[Path] = []
        failed: list[tuple[str, str]] = []
        cancelled_immediate = False
        stopped_gracefully = False
        handled_count = 0

        todo: list[Path] = []
        for vp in videos:
            out_path = expected_output_path(
                video_path=vp,
                target_label=tgt_label,
                output_mode=mode,
                bilingual_pair=bilingual_pair,
                output_dir=output_dir,
            )
            if skip_existing and out_path.is_file() and out_path.stat().st_size > 0:
                skipped.append(vp)
            else:
                todo.append(vp)

        if not todo:
            self.msg_queue.put(
                (
                    "batch_done",
                    {
                        "succeeded": succeeded,
                        "skipped": skipped,
                        "failed": failed,
                        "not_processed": 0,
                        "cancelled_immediate": False,
                        "stopped_gracefully": False,
                        "output_dir": output_dir,
                        "folder_path": folder_path,
                        "total_candidates": len(videos),
                    },
                )
            )
            return

        ffmpeg = find_ffmpeg()
        durations: dict[Path, float] = {}
        for vp in todo:
            if self.cancel_event.is_set():
                cancelled_immediate = True
                break
            durations[vp] = get_video_duration(vp, ffmpeg)

        if cancelled_immediate:
            self.msg_queue.put(
                (
                    "batch_done",
                    {
                        "succeeded": succeeded,
                        "skipped": skipped,
                        "failed": failed,
                        "not_processed": len(todo),
                        "cancelled_immediate": True,
                        "stopped_gracefully": False,
                        "output_dir": output_dir,
                        "folder_path": folder_path,
                        "total_candidates": len(videos),
                    },
                )
            )
            return

        model_size = WHISPER_MODELS[qual_label]
        skip_note = f" · {len(skipped)} ignorée(s)" if skipped else ""
        self.msg_queue.put(
            (
                "batch_progress",
                0.02,
                f"Chargement unique du modèle Whisper ({model_size})…",
                0.0,
                f"Lot : 0 / {len(todo)} à traiter{skip_note} · Estimation en cours…",
            )
        )

        try:
            whisper_model = load_whisper_model(model_size)
        except Exception as exc:
            log_error("Erreur chargement modèle Whisper (lot)", traceback.format_exc())
            self.msg_queue.put(("error", f"Impossible de charger Whisper : {exc}"))
            return

        if self.cancel_event.is_set():
            self.msg_queue.put(
                (
                    "batch_done",
                    {
                        "succeeded": succeeded,
                        "skipped": skipped,
                        "failed": failed,
                        "not_processed": len(todo),
                        "cancelled_immediate": True,
                        "stopped_gracefully": False,
                        "output_dir": output_dir,
                        "folder_path": folder_path,
                        "total_candidates": len(videos),
                    },
                )
            )
            return

        if self.graceful_stop_event.is_set():
            self.msg_queue.put(
                (
                    "batch_done",
                    {
                        "succeeded": succeeded,
                        "skipped": skipped,
                        "failed": failed,
                        "not_processed": len(todo),
                        "cancelled_immediate": False,
                        "stopped_gracefully": True,
                        "output_dir": output_dir,
                        "folder_path": folder_path,
                        "total_candidates": len(videos),
                    },
                )
            )
            return

        translator_cache: dict[tuple[str, str], object] = {}
        total_todo = len(todo)
        total_todo_dur = sum(durations.values())
        use_dur_weights = (
            all(d > 0.5 for d in durations.values()) and total_todo_dur > 0
        )

        completed_weight = 0.0
        done_dur = 0.0
        done_dur_time = 0.0
        done_all_time = 0.0
        done_all_count = 0

        for idx, vp in enumerate(todo, start=1):
            if self.cancel_event.is_set():
                cancelled_immediate = True
                break
            if self.graceful_stop_event.is_set():
                stopped_gracefully = True
                break

            cur_dur = durations.get(vp, 0.0)
            cur_start = time.monotonic()
            rem_durs = sum(durations.get(p, 0.0) for p in todo[idx:])
            rem_count = total_todo - idx

            if use_dur_weights:
                base_frac = completed_weight / total_todo_dur
                cur_share = cur_dur / total_todo_dur
            else:
                base_frac = (idx - 1) / total_todo
                cur_share = 1.0 / total_todo

            def _make_cb(
                _idx: int = idx,
                _name: str = vp.name,
                _cur_dur: float = cur_dur,
                _cur_start: float = cur_start,
                _base_frac: float = base_frac,
                _cur_share: float = cur_share,
                _rem_durs: float = rem_durs,
                _rem_count: int = rem_count,
            ):
                def _cb(frac: float, label: str) -> None:
                    clamped = max(0.0, min(1.0, frac))
                    b_frac = min(1.0, _base_frac + clamped * _cur_share)
                    elapsed_cur = max(0.0, time.monotonic() - _cur_start)

                    eta_sec: float | None = None
                    if done_dur > 0.0 and done_dur_time > 0.0 and _cur_dur > 0.0:
                        rate = done_dur_time / done_dur
                        est_cur_rem = max(0.0, _cur_dur * (1.0 - clamped) * rate)
                        if clamped >= 0.20 and elapsed_cur >= 4.0:
                            live_cur_rem = max(
                                0.0, (elapsed_cur / clamped) - elapsed_cur
                            )
                            est_cur_rem = 0.5 * est_cur_rem + 0.5 * live_cur_rem
                        eta_sec = est_cur_rem + _rem_durs * rate
                    elif done_all_count > 0 and done_all_time > 0.0:
                        avg_file = done_all_time / done_all_count
                        est_cur_rem = max(0.0, avg_file * (1.0 - clamped))
                        eta_sec = est_cur_rem + _rem_count * avg_file
                    elif clamped >= 0.12 and elapsed_cur >= 4.0:
                        est_cur_total = elapsed_cur / clamped
                        est_cur_rem = max(0.0, est_cur_total - elapsed_cur)
                        if use_dur_weights and _cur_dur > 0.0:
                            eta_sec = est_cur_rem + _rem_durs * (
                                est_cur_total / _cur_dur
                            )
                        else:
                            eta_sec = est_cur_rem + _rem_count * est_cur_total

                    eta_txt = (
                        f"Restant env. {_format_eta(eta_sec)}"
                        if eta_sec is not None
                        else "Estimation en cours…"
                    )
                    batch_msg = f"Lot : {_idx} / {total_todo} ({int(b_frac * 100)} %) · {eta_txt}{skip_note}"
                    self.msg_queue.put(
                        (
                            "batch_progress",
                            clamped,
                            f"[{_idx}/{total_todo}] {_short_name(_name, 36)} — {label}",
                            b_frac,
                            batch_msg,
                        )
                    )

                return _cb

            try:
                result = process_video(
                    video_path=vp,
                    source_label=src_label,
                    target_label=tgt_label,
                    quality_label=qual_label,
                    output_mode=mode,
                    subtitle_style=style,
                    progress_cb=_make_cb(),
                    cancel_event=self.cancel_event,
                    bilingual_pair=bilingual_pair,
                    output_dir=output_dir,
                    whisper_model=whisper_model,
                    translator_cache=translator_cache,
                    translation_engine=translation_engine,
                    noise_reduction=noise_reduction,
                    labyrinthe_bg=lab_bg,
                    font_size_label=font_size,
                )
                elapsed_this = max(0.01, time.monotonic() - cur_start)
                succeeded.append(result)
                if run_prefs is not None:
                    _save_run_prefs(run_prefs)
                done_all_time += elapsed_this
                done_all_count += 1
                if cur_dur > 0.0:
                    done_dur += cur_dur
                    done_dur_time += elapsed_this
                completed_weight += cur_dur if use_dur_weights else 1.0
                handled_count += 1
            except CancelledError:
                cancelled_immediate = True
                break
            except Exception as exc:
                log_error(f"Erreur lot ({vp.name})", traceback.format_exc())
                failed.append((vp.name, str(exc)))
                completed_weight += cur_dur if use_dur_weights else 1.0
                handled_count += 1

            if self.graceful_stop_event.is_set():
                stopped_gracefully = True
                break

        not_processed = max(0, total_todo - handled_count)
        self.msg_queue.put(
            (
                "batch_done",
                {
                    "succeeded": succeeded,
                    "skipped": skipped,
                    "failed": failed,
                    "not_processed": not_processed,
                    "cancelled_immediate": cancelled_immediate,
                    "stopped_gracefully": stopped_gracefully,
                    "output_dir": output_dir,
                    "folder_path": folder_path,
                    "total_candidates": len(videos),
                },
            )
        )

    def _poll_queue(self) -> None:
        latest_progress = None
        latest_batch_progress = None
        try:
            while True:
                item = self.msg_queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    latest_progress = item
                elif kind == "batch_progress":
                    latest_batch_progress = item
                elif kind == "done":
                    latest_progress = None
                    result: ProcessResult = item[1]
                    self.is_running = False
                    self._is_batch_running = False
                    self.last_output = result.final_path
                    self._set_controls_state(running=False)
                    self.open_btn.configure(
                        state="normal", text="Ouvrir le dossier du fichier"
                    )
                    self.progress.set(1.0)
                    if result.bilingual:
                        bottom_tag = (
                            "EN" if result.bilingual_pair == BILINGUAL_EN_IT else "FR"
                        )
                        self.status_label.configure(
                            text=(
                                f"Terminé ({result.source_lang} → {bottom_tag} / IT) : "
                                f"{result.sentence_count} phrases incrustées "
                                f"(bas {bottom_tag} + haut IT).\n"
                                f"Fichier : {result.final_path.name}"
                            )
                        )
                    else:
                        self.status_label.configure(
                            text=(
                                f"Terminé ({result.source_lang} → {result.target_lang}) : "
                                f"{result.sentence_count} phrases regroupées en "
                                f"{result.cue_count} sous-titres.\n"
                                f"Fichier : {result.final_path.name}"
                            )
                        )
                elif kind == "batch_done":
                    latest_batch_progress = None
                    latest_progress = None
                    self._handle_batch_done(item[1])
                elif kind == "prepare_done":
                    latest_progress = None
                    draft, run_prefs = item[1], item[2]
                    self.is_running = False
                    self._is_batch_running = False
                    self._load_draft(draft, run_prefs)
                    self.tabview.set(TAB_EDITOR)
                    self._on_tab_change()
                    self._set_controls_state(running=False)
                    self.progress.set(1.0)
                    self.status_label.configure(
                        text=(
                            f"Brouillon prêt : {len(draft.primary_sentences)} phrases. "
                            "Modifiez si besoin puis cliquez sur « Générer le fichier final »."
                        )
                    )
                elif kind == "render_done":
                    latest_progress = None
                    result = item[1]
                    self.is_running = False
                    self._is_batch_running = False
                    self.last_output = result.final_path
                    self._clear_draft()
                    self.tabview.set(TAB_PARAMS)
                    self._on_tab_change()
                    self._set_controls_state(running=False)
                    self.open_btn.configure(
                        state="normal", text="Ouvrir le dossier du fichier"
                    )
                    self.progress.set(1.0)
                    if result.bilingual:
                        bottom_tag = (
                            "EN" if result.bilingual_pair == BILINGUAL_EN_IT else "FR"
                        )
                        self.status_label.configure(
                            text=(
                                f"Terminé ({result.source_lang} → {bottom_tag} / IT) : "
                                f"{result.sentence_count} phrases incrustées "
                                f"(bas {bottom_tag} + haut IT).\n"
                                f"Fichier : {result.final_path.name}"
                            )
                        )
                    else:
                        self.status_label.configure(
                            text=(
                                f"Terminé ({result.source_lang} → {result.target_lang}) : "
                                f"{result.sentence_count} phrases regroupées en "
                                f"{result.cue_count} sous-titres.\n"
                                f"Fichier : {result.final_path.name}"
                            )
                        )
                elif kind == "cancelled_render":
                    latest_progress = None
                    self.is_running = False
                    self._is_batch_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(
                        text="Génération annulée — votre brouillon est conservé dans l'onglet Éditeur."
                    )
                elif kind == "error_render":
                    latest_progress = None
                    latest_batch_progress = None
                    err_msg = item[1]
                    self.is_running = False
                    self._is_batch_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(
                        text=(
                            f"Erreur : {err_msg} (brouillon conservé, détail dans erreur.log)"
                        )
                    )
                    messagebox.showerror(
                        "Erreur",
                        f"{err_msg}\n\nVotre brouillon est conservé dans l'onglet Éditeur.\n"
                        "Un détail a été écrit dans erreur.log.",
                    )
                elif kind == "cancelled":
                    latest_progress = None
                    self.is_running = False
                    self._is_batch_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(text="Traitement annulé.")
                elif kind == "error":
                    latest_progress = None
                    latest_batch_progress = None
                    err_msg = item[1]
                    self.is_running = False
                    self._is_batch_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.batch_progress.set(0.0)
                    self.status_label.configure(
                        text=f"Erreur : {err_msg} (détail dans erreur.log)"
                    )
                    messagebox.showerror(
                        "Erreur", f"{err_msg}\n\nUn détail a été écrit dans erreur.log."
                    )
        except queue.Empty:
            pass

        if latest_progress is not None:
            _, frac, msg = latest_progress
            self.progress.set(frac)
            self.status_label.configure(text=msg)

        if latest_batch_progress is not None:
            _, f_frac, f_msg, b_frac, b_msg = latest_batch_progress
            self.progress.set(f_frac)
            self.status_label.configure(text=f_msg)
            self.batch_progress.set(b_frac)
            self.batch_status_label.configure(
                text=b_msg, text_color=("gray25", "gray80")
            )

        self.after(100, self._poll_queue)

    def _handle_batch_done(self, summary: dict) -> None:
        succeeded: list[ProcessResult] = summary["succeeded"]
        skipped: list[Path] = summary["skipped"]
        failed: list[tuple[str, str]] = summary["failed"]
        not_processed: int = summary["not_processed"]
        cancelled_immediate: bool = summary["cancelled_immediate"]
        stopped_gracefully: bool = summary["stopped_gracefully"]
        output_dir: Path = summary["output_dir"]
        folder_path: Path = summary["folder_path"]

        self.is_running = False
        self._is_batch_running = False
        self._set_controls_state(running=False)

        if succeeded:
            self.last_output = succeeded[-1].final_path
        elif output_dir.is_dir():
            self.last_output = output_dir
        else:
            self.last_output = folder_path

        self.open_btn.configure(state="normal", text="Ouvrir le dossier de sortie")

        if cancelled_immediate:
            title = "Lot annulé"
            self.progress.set(0.0)
            self.status_label.configure(text="Lot annulé immédiatement.")
        elif stopped_gracefully:
            title = "Lot arrêté proprement"
            self.progress.set(1.0 if succeeded else 0.0)
            self.status_label.configure(text="Lot arrêté après la vidéo en cours.")
        else:
            title = "Bilan du lot"
            self.progress.set(1.0 if (succeeded or skipped) else 0.0)
            self.batch_progress.set(1.0)
            self.status_label.configure(
                text=(
                    "Toutes les vidéos étaient déjà traduites."
                    if (not succeeded and not failed and skipped)
                    else "Traitement du dossier terminé."
                )
            )

        parts = [
            f"{len(succeeded)} réussie(s)",
            f"{len(skipped)} ignorée(s)",
            f"{len(failed)} erreur(s)",
        ]
        if not_processed > 0:
            parts.append(f"{not_processed} non traitée(s)")
        short_line = " · ".join(parts)

        self.batch_status_label.configure(
            text=f"{title} : {short_line}",
            text_color=("gray15", "gray90"),
        )

        lines = [
            f"Réussies : {len(succeeded)}",
            f"Ignorées (déjà traduites) : {len(skipped)}",
            f"Erreurs : {len(failed)}",
        ]
        if not_processed > 0:
            lines.append(f"Non traitées : {not_processed}")
        lines.append(f"\nDossier de sortie : {output_dir}")

        if failed:
            lines.append("\nFichiers en erreur (détail complet dans erreur.log) :")
            for fname, err in failed[:5]:
                short_err = err.splitlines()[0][:80]
                lines.append(f"• {fname} : {short_err}")
            if len(failed) > 5:
                lines.append(f"… et {len(failed) - 5} autre(s).")

        messagebox.showinfo(title, "\n".join(lines))

    def _open_output_folder(self) -> None:
        if not self.last_output:
            return
        target = self.last_output.resolve()
        if target.is_dir():
            if sys.platform == "win32":
                subprocess.Popen(["explorer", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        else:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", f"/select,{target}"])
            else:
                subprocess.Popen(["xdg-open", str(target.parent)])


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _install_global_error_hooks()
    app = SubtitleTranslatorApp()
    app.mainloop()

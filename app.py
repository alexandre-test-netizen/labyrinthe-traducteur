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
import multiprocessing
import queue
import subprocess
import threading
import traceback
from tkinter import filedialog, messagebox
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
    LABYRINTHE_FONT_FILE,
    LANGUAGES,
    STYLE_LABYRINTHE,
    SUBTITLE_STYLES,
    WHISPER_MODELS,
    CancelledError,
    ProcessResult,
    find_ffmpeg,
    find_font,
    process_video,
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
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".m4v", ".flv"}
MODE_NORMAL = "Normal"
MODE_FR_IT = "FR / IT"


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
            # CustomTkinter réapplique parfois son icône par défaut ~200 ms après le démarrage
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
        self.geometry("690x615")
        self.minsize(640, 585)

        self.video_path: Path | None = None
        self.last_output: Path | None = None
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False
        self._saved_normal_settings: tuple[str, str, str] | None = None

        self._build_ui()
        self._register_window_drop_zone()
        self._apply_mode_ui_state()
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
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=24, pady=20)

        # En-tête
        ctk.CTkLabel(
            container,
            text="Du Labyrinthe aux Hypothèses",
            font=ctk.CTkFont(size=23, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            container,
            text="Traducteur de sous-titres phrase par phrase (100 % hors-ligne après le 1er téléchargement)",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(anchor="w", pady=(2, 18))

        # Clic 1 / Glisser-déposer : choix de la vidéo
        self._default_drop_border = ("gray65", "gray38")
        self.file_row = ctk.CTkFrame(
            container,
            border_width=2,
            border_color=self._default_drop_border,
            corner_radius=10,
        )
        self.file_row.pack(fill="x", pady=(0, 14))
        self._default_drop_fg = self.file_row.cget("fg_color")

        file_inner = ctk.CTkFrame(self.file_row, fg_color="transparent")
        file_inner.pack(fill="x", padx=12, pady=12)

        self.pick_btn = ctk.CTkButton(
            file_inner,
            text="1. Choisir une vidéo…",
            width=185,
            height=38,
            command=self._choose_video,
        )
        self.pick_btn.pack(side="left")

        file_text_box = ctk.CTkFrame(file_inner, fg_color="transparent")
        file_text_box.pack(side="left", fill="x", expand=True, padx=(14, 4))

        self.file_label = ctk.CTkLabel(
            file_text_box,
            text="Aucune vidéo sélectionnée",
            anchor="w",
            text_color=("gray25", "gray80"),
        )
        self.file_label.pack(fill="x")

        hint_text = (
            "Ou glissez-déposez une vidéo n'importe où dans la fenêtre"
            if self._dnd_enabled
            else "Formats acceptés : mp4, mkv, webm, mov, avi…"
        )
        self.drop_hint_label = ctk.CTkLabel(
            file_text_box,
            text=hint_text,
            anchor="w",
            font=ctk.CTkFont(size=11),
            text_color=("gray45", "gray60"),
        )
        self.drop_hint_label.pack(fill="x")

        # Langues & qualité Whisper
        opts_frame = ctk.CTkFrame(container)
        opts_frame.pack(fill="x", pady=(0, 14))
        opts_frame.grid_columnconfigure((0, 1, 2), weight=1, uniform="col")

        ctk.CTkLabel(opts_frame, text="Langue audio").grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 2)
        )
        self.tgt_label = ctk.CTkLabel(opts_frame, text="Traduire vers")
        self.tgt_label.grid(row=0, column=1, sticky="w", padx=12, pady=(10, 2))
        ctk.CTkLabel(opts_frame, text="Qualité Whisper").grid(
            row=0, column=2, sticky="w", padx=12, pady=(10, 2)
        )

        self.src_var = ctk.StringVar(value="Détection auto")
        self.src_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.src_var,
            values=["Détection auto"] + list(LANGUAGES.keys()),
        )
        self.src_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))

        self.tgt_var = ctk.StringVar(value="Français")
        self.tgt_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.tgt_var,
            values=list(LANGUAGES.keys()),
        )
        self.tgt_menu.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 12))

        self.qual_var = ctk.StringVar(value="Précise (medium)")
        self.qual_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.qual_var,
            values=list(WHISPER_MODELS.keys()),
        )
        self.qual_menu.grid(row=1, column=2, sticky="ew", padx=12, pady=(0, 12))

        # Mode bilingue + Format de sortie + style d'incrustation
        out_frame = ctk.CTkFrame(container)
        out_frame.pack(fill="x", pady=(0, 18))

        bilingual_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        bilingual_row.pack(fill="x", padx=12, pady=(12, 4))
        ctk.CTkLabel(bilingual_row, text="Mode").pack(side="left")

        self.bilingual_mode_var = ctk.StringVar(value=MODE_NORMAL)
        self.bilingual_seg = ctk.CTkSegmentedButton(
            bilingual_row,
            values=[MODE_NORMAL, MODE_FR_IT],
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
        self.bilingual_note_label.pack(fill="x", padx=12, pady=(0, 6))

        mode_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        mode_row.pack(fill="x", padx=12, pady=(0, 8))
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
        style_row.pack(fill="x", padx=12, pady=(0, 12))
        self.style_label = ctk.CTkLabel(style_row, text="Style (MP4 incrusté)")
        self.style_label.pack(side="left")

        self.style_var = ctk.StringVar(value=STYLE_LABYRINTHE)
        self.style_menu = ctk.CTkOptionMenu(
            style_row,
            variable=self.style_var,
            values=SUBTITLE_STYLES,
            width=240,
        )
        self.style_menu.pack(side="right")

        # Bouton principal (devient "Annuler" pendant l'exécution)
        self.run_btn = ctk.CTkButton(
            container,
            text="Traduire les sous-titres",
            height=46,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=("#1f8b4c", "#239b56"),
            hover_color=("#186f3c", "#1d8348"),
            command=self._on_primary_click,
        )
        self.run_btn.pack(fill="x", pady=(0, 14))

        # Progression & statut
        self.progress = ctk.CTkProgressBar(container, height=12)
        self.progress.set(0.0)
        self.progress.pack(fill="x", pady=(0, 6))

        self.status_label = ctk.CTkLabel(
            container,
            text="Prêt.",
            anchor="w",
            wraplength=630,
            justify="left",
            text_color=("gray25", "gray80"),
        )
        self.status_label.pack(fill="x", pady=(0, 10))

        # Ouvrir le dossier du fichier produit
        self.open_btn = ctk.CTkButton(
            container,
            text="Ouvrir le dossier du fichier",
            height=34,
            state="disabled",
            fg_color="transparent",
            border_width=1,
            text_color=("gray20", "gray90"),
            command=self._open_output_folder,
        )
        self.open_btn.pack(anchor="e")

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
                    "(.mp4, .mkv, .webm, .mov, .avi, .m4v, .flv, .wmv)."
                )
            )
        return getattr(event, "action", None)

    def _on_bilingual_mode_change(self, selected: str) -> None:
        if self.is_running:
            return
        if selected == MODE_FR_IT:
            if self._saved_normal_settings is None:
                self._saved_normal_settings = (
                    self.tgt_var.get(),
                    self.mode_var.get(),
                    self.style_var.get(),
                )
            self.tgt_var.set("Français")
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
        if self.bilingual_mode_var.get() == MODE_FR_IT:
            self.tgt_menu.configure(state="disabled")
            self.tgt_label.configure(text_color=("gray55", "gray45"))
            self.mode_seg.configure(state="disabled")
            self.mode_label.configure(text_color=("gray55", "gray45"))
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))
            self.bilingual_note_label.configure(
                text="FR (Labyrinthe) en bas · IT (Classique blanc, discret) en haut · MP4 seul (sans .srt)"
            )
        else:
            self.tgt_menu.configure(state="normal")
            self.tgt_label.configure(text_color=("gray10", "gray90"))
            self.mode_seg.configure(state="normal")
            self.mode_label.configure(text_color=("gray10", "gray90"))
            self.bilingual_note_label.configure(text="")
            self._on_mode_change(self.mode_var.get())

    def _on_mode_change(self, selected_mode: str) -> None:
        if self.is_running or self.bilingual_mode_var.get() == MODE_FR_IT:
            return
        if selected_mode == "MP4 incrusté":
            self.style_menu.configure(state="normal")
            self.style_label.configure(text_color=("gray10", "gray90"))
        else:
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))

    def _choose_video(self) -> None:
        path_str = filedialog.askopenfilename(
            title="Choisir une vidéo",
            filetypes=[
                ("Vidéos", "*.mp4 *.mkv *.avi *.mov *.webm *.wmv *.m4v *.flv"),
                ("Tous les fichiers", "*.*"),
            ],
        )
        if not path_str:
            return
        self._preload_video(
            Path(path_str),
            "Vidéo prête. Cliquez sur « Traduire les sous-titres ».",
        )

    def _preload_video(self, path: Path, status_text: str | None = None) -> None:
        self.video_path = path.resolve()
        name = self.video_path.name
        if len(name) > 52:
            name = name[:26] + "…" + name[-22:]
        self.file_label.configure(text=name, text_color=("gray10", "gray95"))
        if self._dnd_enabled:
            self.drop_hint_label.configure(
                text="Glissez-déposez une autre vidéo pour remplacer"
            )
        self.status_label.configure(
            text=status_text
            or "Vidéo chargée depuis le Téléchargeur. Cliquez sur « Traduire les sous-titres »."
        )

    def _set_controls_state(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.pick_btn.configure(state=state)
        self.src_menu.configure(state=state)
        self.qual_menu.configure(state=state)
        self.bilingual_seg.configure(state=state)
        if running:
            self._reset_drop_zone_style()
            self.tgt_menu.configure(state="disabled")
            self.tgt_label.configure(text_color=("gray55", "gray45"))
            self.mode_seg.configure(state="disabled")
            self.mode_label.configure(text_color=("gray55", "gray45"))
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))
            self.run_btn.configure(
                state="normal",
                text="Annuler le traitement",
                fg_color=("#b03a2e", "#c0392b"),
                hover_color=("#922b21", "#a93226"),
            )
        else:
            self.run_btn.configure(
                state="normal",
                text="Traduire les sous-titres",
                fg_color=("#1f8b4c", "#239b56"),
                hover_color=("#186f3c", "#1d8348"),
            )
            self._apply_mode_ui_state()

    def _on_primary_click(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.run_btn.configure(state="disabled", text="Annulation en cours…")
            self.status_label.configure(text="Annulation demandée, patientez…")
            return
        self._start_translation()

    def _start_translation(self) -> None:
        if not self.video_path:
            messagebox.showwarning("Aucune vidéo", "Sélectionnez d'abord une vidéo.")
            return

        is_bilingual = self.bilingual_mode_var.get() == MODE_FR_IT
        mode = "MP4 incrusté" if is_bilingual else self.mode_var.get()
        style = STYLE_LABYRINTHE if is_bilingual else self.style_var.get()
        target = "Français" if is_bilingual else self.tgt_var.get()

        if mode in ("MKV activable", "MP4 incrusté") and not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "Le mode sélectionné nécessite ffmpeg.exe dans le dossier du logiciel "
                "(ou dans le PATH système).\n\n"
                "Utilisez « Fichier .srt » si vous ne voulez pas installer FFmpeg.",
            )
            return

        if mode == "MP4 incrusté" and style == STYLE_LABYRINTHE:
            if find_font(LABYRINTHE_FONT_FILE) is None:
                messagebox.showerror(
                    "Police manquante",
                    f"Le fichier fonts/{LABYRINTHE_FONT_FILE} est introuvable.\n\n"
                    "Placez-le dans le dossier fonts/ ou choisissez « Classique blanc ».",
                )
                return

        self.is_running = True
        self.cancel_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_controls_state(running=True)
        self.progress.set(0.01)
        self.status_label.configure(text="Démarrage…")

        args = (
            self.video_path,
            self.src_var.get(),
            target,
            self.qual_var.get(),
            mode,
            style,
            is_bilingual,
        )
        thread = threading.Thread(target=self._worker, args=args, daemon=True)
        thread.start()

    def _worker(
        self,
        video_path: Path,
        src_label: str,
        tgt_label: str,
        qual_label: str,
        mode: str,
        style: str,
        bilingual_fr_it: bool,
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
                bilingual_fr_it=bilingual_fr_it,
            )
            self.msg_queue.put(("done", result))
        except CancelledError:
            self.msg_queue.put(("cancelled",))
        except Exception as exc:
            log_error("Erreur traitement vidéo", traceback.format_exc())
            self.msg_queue.put(("error", str(exc)))

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.msg_queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    _, frac, msg = item
                    self.progress.set(frac)
                    self.status_label.configure(text=msg)
                elif kind == "done":
                    result: ProcessResult = item[1]
                    self.is_running = False
                    self.last_output = result.final_path
                    self._set_controls_state(running=False)
                    self.open_btn.configure(state="normal")
                    self.progress.set(1.0)
                    if result.bilingual:
                        self.status_label.configure(
                            text=(
                                f"Terminé ({result.source_lang} → FR / IT) : "
                                f"{result.sentence_count} phrases incrustées (bas FR + haut IT).\n"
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
                elif kind == "cancelled":
                    self.is_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(text="Traitement annulé.")
                elif kind == "error":
                    err_msg = item[1]
                    self.is_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(
                        text=f"Erreur : {err_msg} (détail dans erreur.log)"
                    )
                    messagebox.showerror(
                        "Erreur", f"{err_msg}\n\nUn détail a été écrit dans erreur.log."
                    )
        except queue.Empty:
            pass
        finally:
            self.after(100, self._poll_queue)

    def _open_output_folder(self) -> None:
        if not self.last_output:
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{self.last_output.resolve()}"])
        else:
            subprocess.Popen(["xdg-open", str(self.last_output.parent)])


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _install_global_error_hooks()
    app = SubtitleTranslatorApp()
    app.mainloop()from __future__ import annotations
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
import multiprocessing
import queue
import subprocess
import threading
import traceback
from tkinter import filedialog, messagebox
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
    LABYRINTHE_FONT_FILE,
    LANGUAGES,
    STYLE_LABYRINTHE,
    SUBTITLE_STYLES,
    WHISPER_MODELS,
    CancelledError,
    ProcessResult,
    find_ffmpeg,
    find_font,
    process_video,
)

if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "DuLabyrinthe.Traducteur"  # Mets "DuLabyrinthe.Telechargeur" dans le Téléchargeur
        )
    except Exception:
        pass

APP_TITLE = "Du Labyrinthe aux Hypothèses - Traducteur"
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".m4v", ".flv"}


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
            # CustomTkinter réapplique parfois son icône par défaut ~200 ms après le démarrage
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
        self.geometry("690x560")
        self.minsize(640, 530)

        self.video_path: Path | None = None
        self.last_output: Path | None = None
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False

        self._build_ui()
        self._register_window_drop_zone()
        self._on_mode_change(self.mode_var.get())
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
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=24, pady=20)

        # En-tête
        ctk.CTkLabel(
            container,
            text="Du Labyrinthe aux Hypothèses",
            font=ctk.CTkFont(size=23, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            container,
            text="Traducteur de sous-titres phrase par phrase (100 % hors-ligne après le 1er téléchargement)",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(anchor="w", pady=(2, 18))

        # Clic 1 / Glisser-déposer : choix de la vidéo
        self._default_drop_border = ("gray65", "gray38")
        self.file_row = ctk.CTkFrame(
            container,
            border_width=2,
            border_color=self._default_drop_border,
            corner_radius=10,
        )
        self.file_row.pack(fill="x", pady=(0, 14))
        self._default_drop_fg = self.file_row.cget("fg_color")

        file_inner = ctk.CTkFrame(self.file_row, fg_color="transparent")
        file_inner.pack(fill="x", padx=12, pady=12)

        self.pick_btn = ctk.CTkButton(
            file_inner,
            text="1. Choisir une vidéo…",
            width=185,
            height=38,
            command=self._choose_video,
        )
        self.pick_btn.pack(side="left")

        file_text_box = ctk.CTkFrame(file_inner, fg_color="transparent")
        file_text_box.pack(side="left", fill="x", expand=True, padx=(14, 4))

        self.file_label = ctk.CTkLabel(
            file_text_box,
            text="Aucune vidéo sélectionnée",
            anchor="w",
            text_color=("gray25", "gray80"),
        )
        self.file_label.pack(fill="x")

        hint_text = (
            "Ou glissez-déposez une vidéo n'importe où dans la fenêtre"
            if self._dnd_enabled
            else "Formats acceptés : mp4, mkv, webm, mov, avi…"
        )
        self.drop_hint_label = ctk.CTkLabel(
            file_text_box,
            text=hint_text,
            anchor="w",
            font=ctk.CTkFont(size=11),
            text_color=("gray45", "gray60"),
        )
        self.drop_hint_label.pack(fill="x")

        # Langues & qualité Whisper
        opts_frame = ctk.CTkFrame(container)
        opts_frame.pack(fill="x", pady=(0, 14))
        opts_frame.grid_columnconfigure((0, 1, 2), weight=1, uniform="col")

        ctk.CTkLabel(opts_frame, text="Langue audio").grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 2)
        )
        ctk.CTkLabel(opts_frame, text="Traduire vers").grid(
            row=0, column=1, sticky="w", padx=12, pady=(10, 2)
        )
        ctk.CTkLabel(opts_frame, text="Qualité Whisper").grid(
            row=0, column=2, sticky="w", padx=12, pady=(10, 2)
        )

        self.src_var = ctk.StringVar(value="Détection auto")
        self.src_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.src_var,
            values=["Détection auto"] + list(LANGUAGES.keys()),
        )
        self.src_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))

        self.tgt_var = ctk.StringVar(value="Français")
        self.tgt_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.tgt_var,
            values=list(LANGUAGES.keys()),
        )
        self.tgt_menu.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 12))

        self.qual_var = ctk.StringVar(value="Précise (medium)")
        self.qual_menu = ctk.CTkOptionMenu(
            opts_frame,
            variable=self.qual_var,
            values=list(WHISPER_MODELS.keys()),
        )
        self.qual_menu.grid(row=1, column=2, sticky="ew", padx=12, pady=(0, 12))

        # Format de sortie + style d'incrustation
        out_frame = ctk.CTkFrame(container)
        out_frame.pack(fill="x", pady=(0, 18))

        mode_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        mode_row.pack(fill="x", padx=12, pady=(12, 8))
        ctk.CTkLabel(mode_row, text="Format de sortie").pack(side="left")

        self.mode_var = ctk.StringVar(value="MP4 incrusté")
        self.mode_seg = ctk.CTkSegmentedButton(
            mode_row,
            values=["Fichier .srt", "MKV activable", "MP4 incrusté"],
            variable=self.mode_var,
            command=self._on_mode_change,
        )
        self.mode_seg.pack(side="right")

        style_row = ctk.CTkFrame(out_frame, fg_color="transparent")
        style_row.pack(fill="x", padx=12, pady=(0, 12))
        self.style_label = ctk.CTkLabel(style_row, text="Style (MP4 incrusté)")
        self.style_label.pack(side="left")

        self.style_var = ctk.StringVar(value=STYLE_LABYRINTHE)
        self.style_menu = ctk.CTkOptionMenu(
            style_row,
            variable=self.style_var,
            values=SUBTITLE_STYLES,
            width=240,
        )
        self.style_menu.pack(side="right")

        # Bouton principal (devient "Annuler" pendant l'exécution)
        self.run_btn = ctk.CTkButton(
            container,
            text="Traduire les sous-titres",
            height=46,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=("#1f8b4c", "#239b56"),
            hover_color=("#186f3c", "#1d8348"),
            command=self._on_primary_click,
        )
        self.run_btn.pack(fill="x", pady=(0, 14))

        # Progression & statut
        self.progress = ctk.CTkProgressBar(container, height=12)
        self.progress.set(0.0)
        self.progress.pack(fill="x", pady=(0, 6))

        self.status_label = ctk.CTkLabel(
            container,
            text="Prêt.",
            anchor="w",
            wraplength=630,
            justify="left",
            text_color=("gray25", "gray80"),
        )
        self.status_label.pack(fill="x", pady=(0, 10))

        # Ouvrir le dossier du fichier produit
        self.open_btn = ctk.CTkButton(
            container,
            text="Ouvrir le dossier du fichier",
            height=34,
            state="disabled",
            fg_color="transparent",
            border_width=1,
            text_color=("gray20", "gray90"),
            command=self._open_output_folder,
        )
        self.open_btn.pack(anchor="e")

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
                    "(.mp4, .mkv, .webm, .mov, .avi, .m4v, .flv, .wmv)."
                )
            )
        return getattr(event, "action", None)

    def _on_mode_change(self, selected_mode: str) -> None:
        if self.is_running:
            return
        if selected_mode == "MP4 incrusté":
            self.style_menu.configure(state="normal")
            self.style_label.configure(text_color=("gray10", "gray90"))
        else:
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))

    def _choose_video(self) -> None:
        path_str = filedialog.askopenfilename(
            title="Choisir une vidéo",
            filetypes=[
                ("Vidéos", "*.mp4 *.mkv *.avi *.mov *.webm *.wmv *.m4v *.flv"),
                ("Tous les fichiers", "*.*"),
            ],
        )
        if not path_str:
            return
        self._preload_video(
            Path(path_str),
            "Vidéo prête. Cliquez sur « Traduire les sous-titres ».",
        )

    def _preload_video(self, path: Path, status_text: str | None = None) -> None:
        self.video_path = path.resolve()
        name = self.video_path.name
        if len(name) > 52:
            name = name[:26] + "…" + name[-22:]
        self.file_label.configure(text=name, text_color=("gray10", "gray95"))
        if self._dnd_enabled:
            self.drop_hint_label.configure(
                text="Glissez-déposez une autre vidéo pour remplacer"
            )
        self.status_label.configure(
            text=status_text
            or "Vidéo chargée depuis le Téléchargeur. Cliquez sur « Traduire les sous-titres »."
        )

    def _set_controls_state(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.pick_btn.configure(state=state)
        self.src_menu.configure(state=state)
        self.tgt_menu.configure(state=state)
        self.qual_menu.configure(state=state)
        self.mode_seg.configure(state=state)
        if running:
            self._reset_drop_zone_style()
            self.style_menu.configure(state="disabled")
            self.style_label.configure(text_color=("gray55", "gray45"))
            self.run_btn.configure(
                state="normal",
                text="Annuler le traitement",
                fg_color=("#b03a2e", "#c0392b"),
                hover_color=("#922b21", "#a93226"),
            )
        else:
            self.run_btn.configure(
                state="normal",
                text="Traduire les sous-titres",
                fg_color=("#1f8b4c", "#239b56"),
                hover_color=("#186f3c", "#1d8348"),
            )
            self._on_mode_change(self.mode_var.get())

    def _on_primary_click(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.run_btn.configure(state="disabled", text="Annulation en cours…")
            self.status_label.configure(text="Annulation demandée, patientez…")
            return
        self._start_translation()

    def _start_translation(self) -> None:
        if not self.video_path:
            messagebox.showwarning("Aucune vidéo", "Sélectionnez d'abord une vidéo.")
            return

        mode = self.mode_var.get()
        style = self.style_var.get()

        if mode in ("MKV activable", "MP4 incrusté") and not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "Le mode sélectionné nécessite ffmpeg.exe dans le dossier du logiciel "
                "(ou dans le PATH système).\n\n"
                "Utilisez « Fichier .srt » si vous ne voulez pas installer FFmpeg.",
            )
            return

        if mode == "MP4 incrusté" and style == STYLE_LABYRINTHE:
            if find_font(LABYRINTHE_FONT_FILE) is None:
                messagebox.showerror(
                    "Police manquante",
                    f"Le fichier fonts/{LABYRINTHE_FONT_FILE} est introuvable.\n\n"
                    "Placez-le dans le dossier fonts/ ou choisissez « Classique blanc ».",
                )
                return

        self.is_running = True
        self.cancel_event.clear()
        self.last_output = None
        self.open_btn.configure(state="disabled")
        self._set_controls_state(running=True)
        self.progress.set(0.01)
        self.status_label.configure(text="Démarrage…")

        args = (
            self.video_path,
            self.src_var.get(),
            self.tgt_var.get(),
            self.qual_var.get(),
            mode,
            style,
        )
        thread = threading.Thread(target=self._worker, args=args, daemon=True)
        thread.start()

    def _worker(
        self,
        video_path: Path,
        src_label: str,
        tgt_label: str,
        qual_label: str,
        mode: str,
        style: str,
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
            )
            self.msg_queue.put(("done", result))
        except CancelledError:
            self.msg_queue.put(("cancelled",))
        except Exception as exc:
            log_error("Erreur traitement vidéo", traceback.format_exc())
            self.msg_queue.put(("error", str(exc)))

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.msg_queue.get_nowait()
                kind = item[0]
                if kind == "progress":
                    _, frac, msg = item
                    self.progress.set(frac)
                    self.status_label.configure(text=msg)
                elif kind == "done":
                    result: ProcessResult = item[1]
                    self.is_running = False
                    self.last_output = result.final_path
                    self._set_controls_state(running=False)
                    self.open_btn.configure(state="normal")
                    self.progress.set(1.0)
                    self.status_label.configure(
                        text=(
                            f"Terminé ({result.source_lang} → {result.target_lang}) : "
                            f"{result.sentence_count} phrases regroupées en "
                            f"{result.cue_count} sous-titres.\n"
                            f"Fichier : {result.final_path.name}"
                        )
                    )
                elif kind == "cancelled":
                    self.is_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(text="Traitement annulé.")
                elif kind == "error":
                    err_msg = item[1]
                    self.is_running = False
                    self._set_controls_state(running=False)
                    self.progress.set(0.0)
                    self.status_label.configure(
                        text=f"Erreur : {err_msg} (détail dans erreur.log)"
                    )
                    messagebox.showerror(
                        "Erreur", f"{err_msg}\n\nUn détail a été écrit dans erreur.log."
                    )
        except queue.Empty:
            pass
        finally:
            self.after(100, self._poll_queue)

    def _open_output_folder(self) -> None:
        if not self.last_output:
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{self.last_output.resolve()}"])
        else:
            subprocess.Popen(["xdg-open", str(self.last_output.parent)])


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _install_global_error_hooks()
    app = SubtitleTranslatorApp()
    app.mainloop()

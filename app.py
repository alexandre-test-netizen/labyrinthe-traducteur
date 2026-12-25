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

from __future__ import annotations


import datetime
import multiprocessing
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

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

APP_TITLE = "Du Labyrinthe aux Hypothèses - Traducteur"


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


class SubtitleTranslatorApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.title(APP_TITLE)
        self.geometry("690x540")
        self.minsize(640, 510)

        self.video_path: Path | None = None
        self.last_output: Path | None = None
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False

        self._build_ui()
        self._on_mode_change(self.mode_var.get())
        self.after(100, self._poll_queue)
        self.after(100, self._poll_queue)
        if len(sys.argv) > 1:
            candidate = Path(sys.argv[1])
            if candidate.is_file():
                self.after(150, lambda p=candidate: self._preload_video(p))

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

        # Clic 1 : choix de la vidéo
        file_row = ctk.CTkFrame(container)
        file_row.pack(fill="x", pady=(0, 14))
        self.pick_btn = ctk.CTkButton(
            file_row,
            text="1. Choisir une vidéo…",
            width=185,
            height=38,
            command=self._choose_video,
        )
        self.pick_btn.pack(side="left", padx=12, pady=12)

        self.file_label = ctk.CTkLabel(
            file_row,
            text="Aucune vidéo sélectionnée",
            anchor="w",
            text_color=("gray35", "gray70"),
        )
        self.file_label.pack(side="left", fill="x", expand=True, padx=(4, 12))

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
        self.video_path = Path(path_str)
        name = self.video_path.name
        if len(name) > 52:
            name = name[:26] + "…" + name[-22:]
        self.file_label.configure(text=name, text_color=("gray10", "gray95"))
        self.status_label.configure(
            text="Vidéo prête. Cliquez sur « Traduire les sous-titres »."
        )

    def _preload_video(self, path: Path) -> None:
        self.video_path = path.resolve()
        name = self.video_path.name
        if len(name) > 52:
            name = name[:26] + "…" + name[-22:]
        self.file_label.configure(text=name, text_color=("gray10", "gray95"))
        self.status_label.configure(
            text="Vidéo chargée depuis le Téléchargeur. Cliquez sur « Traduire les sous-titres »."
        )

    def _set_controls_state(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.pick_btn.configure(state=state)
        self.src_menu.configure(state=state)
        self.tgt_menu.configure(state=state)
        self.qual_menu.configure(state=state)
        self.mode_seg.configure(state=state)
        if running:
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

import gc
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import argostranslate.package
import argostranslate.translate
from faster_whisper import WhisperModel
from PIL import ImageFont

import av

# Compatibilité entre faster-whisper et les versions récentes de PyAV (sans metadata_errors)
if not getattr(av.open, "_labyrinthe_patched", False):
    _orig_av_open = av.open

    def _compat_av_open(*args, **kwargs):
        try:
            return _orig_av_open(*args, **kwargs)
        except TypeError as exc:
            if "metadata_errors" in kwargs and "metadata_errors" in str(exc):
                kwargs = dict(kwargs)
                kwargs.pop("metadata_errors", None)
                return _orig_av_open(*args, **kwargs)
            raise

    _compat_av_open._labyrinthe_patched = True  # type: ignore[attr-defined]
    av.open = _compat_av_open

import pickle
import torch

# Compatibilité Argos Translate (anciens modèles Stanza .pt) / PyTorch 2.6+
if not getattr(torch.load, "_labyrinthe_patched", False):
    _orig_torch_load = torch.load

    def _is_argos_stanza_file(target) -> bool:
        raw = (
            target
            if isinstance(target, (str, os.PathLike))
            else getattr(target, "name", None)
        )
        if not isinstance(raw, (str, os.PathLike)):
            return False
        norm = os.fspath(raw).replace("\\", "/").lower()
        return (
            "/argos-translate/packages/" in norm
            and "/stanza/" in norm
            and norm.endswith(".pt")
        )

    def _compat_torch_load(*args, **kwargs):
        try:
            return _orig_torch_load(*args, **kwargs)
        except pickle.UnpicklingError as exc:
            msg = str(exc)
            target = args[0] if args else kwargs.get("f")
            if (
                kwargs.get("weights_only") is not False
                and _is_argos_stanza_file(target)
                and ("weights_only" in msg or "zipfile" in msg)
            ):
                if hasattr(target, "seek"):
                    try:
                        target.seek(0)
                    except Exception:
                        pass
                patched_kwargs = dict(kwargs)
                patched_kwargs["weights_only"] = False
                return _orig_torch_load(*args, **patched_kwargs)
            raise

    _compat_torch_load._labyrinthe_patched = True  # type: ignore[attr-defined]
    torch.load = _compat_torch_load

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".m4v", ".flv"}

# Nom affiché -> (code ISO 639-1 pour Whisper/Argos, code ISO 639-2 pour MKV)
LANGUAGES: dict[str, tuple[str, str]] = {
    "Français": ("fr", "fre"),
    "Anglais": ("en", "eng"),
    "Espagnol": ("es", "spa"),
    "Allemand": ("de", "ger"),
    "Italien": ("it", "ita"),
    "Portugais": ("pt", "por"),
    "Néerlandais": ("nl", "dut"),
    "Finnois": ("fi", "fin"),
    "Suédois": ("sv", "swe"),
    "Russe": ("ru", "rus"),
    "Polonais": ("pl", "pol"),
    "Arabe": ("ar", "ara"),
    "Chinois": ("zh", "chi"),
    "Japonais": ("ja", "jpn"),
    "Coréen": ("ko", "kor"),
}

_LANG_ISO2_PATTERN = "|".join(re.escape(v[0]) for v in LANGUAGES.values())
_GENERATED_MKV_RE = re.compile(rf"\.(?:{_LANG_ISO2_PATTERN})\.mkv$", re.IGNORECASE)
_GENERATED_MP4_RE = re.compile(r"\.sous-titres\.mp4$", re.IGNORECASE)

WHISPER_MODELS: dict[str, str] = {
    "Rapide (small)": "small",
    "Précise (medium)": "medium",
}

STYLE_LABYRINTHE = "Sous titre Labyrinthe"
STYLE_CLASSIC = "Classique blanc"
SUBTITLE_STYLES: list[str] = [STYLE_LABYRINTHE, STYLE_CLASSIC]

# Modes bilingues supportés : identifiant -> (code bas, code haut, tag bas, tag haut, suffixe sortie)
BILINGUAL_FR_IT = "fr-it"
BILINGUAL_EN_IT = "en-it"
BILINGUAL_PAIRS: dict[str, tuple[str, str, str, str, str]] = {
    BILINGUAL_FR_IT: ("fr", "it", "FR", "IT", ".fr-it.sous-titres.mp4"),
    BILINGUAL_EN_IT: ("en", "it", "EN", "IT", ".en-it.sous-titres.mp4"),
}

# Moteurs de traduction disponibles
ENGINE_ARGOS = "Argos (rapide)"
ENGINE_NLLB_600M = "NLLB-200 600M"
ENGINE_NLLB_1_3B = "NLLB-200 1.3B"
TRANSLATION_ENGINES: list[str] = [
    ENGINE_ARGOS,
    ENGINE_NLLB_600M,
    ENGINE_NLLB_1_3B,
]

# Modèles NLLB-200 au format CTranslate2 int8 : libellé -> (dossier local, repo Hugging Face)
NLLB_MODELS: dict[str, tuple[str, str]] = {
    ENGINE_NLLB_600M: (
        "nllb-200-distilled-600M-ct2-int8",
        "JustFrederik/nllb-200-distilled-600M-ct2-int8",
    ),
    ENGINE_NLLB_1_3B: (
        "nllb-200-distilled-1.3B-ct2-int8",
        "OpenNMT/nllb-200-distilled-1.3B-ct2-int8",
    ),
}

# Codes ISO 639-1 -> FLORES-200 (utilisés par NLLB-200)
FLORES_CODES: dict[str, str] = {
    "fr": "fra_Latn",
    "en": "eng_Latn",
    "es": "spa_Latn",
    "de": "deu_Latn",
    "it": "ita_Latn",
    "pt": "por_Latn",
    "nl": "nld_Latn",
    "fi": "fin_Latn",
    "sv": "swe_Latn",
    "ru": "rus_Cyrl",
    "pl": "pol_Latn",
    "ar": "arb_Arab",
    "zh": "zho_Hans",
    "ja": "jpn_Jpan",
    "ko": "kor_Hang",
    # Langues source additionnelles courantes (détection auto Whisper)
    "da": "dan_Latn",
    "no": "nob_Latn",
    "nb": "nob_Latn",
    "tr": "tur_Latn",
    "uk": "ukr_Cyrl",
    "ro": "ron_Latn",
    "el": "ell_Grek",
    "cs": "ces_Latn",
    "hu": "hun_Latn",
    "bg": "bul_Cyrl",
    "sk": "slk_Latn",
    "sl": "slv_Latn",
    "hr": "hrv_Latn",
    "ca": "cat_Latn",
    "he": "heb_Hebr",
    "hi": "hin_Deva",
    "vi": "vie_Latn",
    "th": "tha_Thai",
    "id": "ind_Latn",
}

# Niveaux de réduction de bruit / filtrage anti-silence (Silero VAD dans faster-whisper)
VAD_OFF = "Désactivé (aucune coupure)"
VAD_SOFT = "Doux (voix faibles / musique)"
VAD_BALANCED = "Équilibré (défaut)"
VAD_STRICT = "Strict (fond très bruité)"
NOISE_REDUCTION_MODES: dict[str, tuple[bool, dict | None]] = {
    VAD_OFF: (False, None),
    VAD_SOFT: (
        True,
        {
            "threshold": 0.30,
            "min_silence_duration_ms": 1200,
            "speech_pad_ms": 500,
        },
    ),
    VAD_BALANCED: (
        True,
        {
            "threshold": 0.45,
            "min_silence_duration_ms": 800,
            "speech_pad_ms": 400,
        },
    ),
    VAD_STRICT: (
        True,
        {
            "threshold": 0.65,
            "min_silence_duration_ms": 450,
            "speech_pad_ms": 250,
        },
    ),
}
NOISE_REDUCTION_DEFAULT = VAD_BALANCED

# Courtes amorces ponctuées pour encourager Whisper (utilisées seulement si la langue source est choisie)
PUNCTUATION_PROMPTS: dict[str, str] = {
    "fr": "Bonjour. Voici une phrase complète, avec la ponctuation.",
    "en": "Hello. This is a complete sentence, with punctuation.",
    "it": "Ciao. Questa è una frase completa, con la punteggiatura.",
    "es": "Hola. Esta es una frase completa, con puntuación.",
    "de": "Hallo. Das ist ein vollständiger Satz, mit Zeichensetzung.",
    "pt": "Olá. Esta é uma frase completa, com pontuação.",
    "nl": "Hallo. Dit is een volledige zin, met leestekens.",
    "fi": "Hei. Tämä on kokonainen lause, jossa on välimerkit.",
}

_TERMINAL_PUNCT_CHARS = set(".!?…。？！")
_NON_TERMINAL_PUNCT_CHARS = set(",;:—–-、，；：")
_CLOSING_WRAPPER_CHARS = "\"'»”’)]}」』"


def _strip_closing_wrappers(text: str) -> str:
    return text.rstrip().rstrip(_CLOSING_WRAPPER_CHARS).rstrip()


def _last_significant_char(text: str) -> str:
    core = _strip_closing_wrappers(text)
    return core[-1] if core else ""


def _default_period_for_lang(lang_code: str) -> str:
    code = (lang_code or "").lower().split("-")[0]
    return "。" if code in ("zh", "ja") else "."


def _ensure_terminal_punctuation(
    sentences: list["Sentence"], lang_code: str
) -> list["Sentence"]:
    """Ajoute un point de fin de phrase lorsqu'il manque en fin d'énoncé complet."""
    if not sentences:
        return sentences

    period = _default_period_for_lang(lang_code)
    result: list[Sentence] = []
    total = len(sentences)

    for i, sent in enumerate(sentences):
        text = sent.text.strip()
        if not text:
            continue
        last_ch = _last_significant_char(text)
        if (
            not last_ch
            or last_ch in _TERMINAL_PUNCT_CHARS
            or last_ch in _NON_TERMINAL_PUNCT_CHARS
        ):
            result.append(sent)
            continue

        # Évite de placer un point en plein milieu d'une phrase coupée (suite en minuscule)
        is_last = i == total - 1
        should_add = is_last
        if not is_last:
            nxt_text = sentences[i + 1].text.strip().lstrip("\"'«“‘([「『")
            should_add = bool(not nxt_text or not nxt_text[0].islower())

        if should_add:
            text = f"{text}{period}"
        result.append(Sentence(sent.start, sent.end, text))

    return result


def _restore_terminal_punctuation(src_text: str, tgt_text: str, tgt_lang: str) -> str:
    """Restaure la ponctuation finale si le moteur de traduction l'a supprimée."""
    cleaned = tgt_text.strip()
    if not cleaned:
        return tgt_text

    src_core = _strip_closing_wrappers(src_text)
    src_last = src_core[-1] if src_core else ""
    if src_last not in _TERMINAL_PUNCT_CHARS:
        return cleaned

    tgt_last = _last_significant_char(cleaned)
    if tgt_last in _TERMINAL_PUNCT_CHARS or tgt_last in _NON_TERMINAL_PUNCT_CHARS:
        return cleaned

    tgt_code = (tgt_lang or "").lower().split("-")[0]
    if src_core.endswith("..."):
        end_mark = "..."
    elif src_last in ("?", "？"):
        end_mark = "？" if tgt_code in ("zh", "ja") else "?"
    elif src_last in ("!", "！"):
        end_mark = "！" if tgt_code in ("zh", "ja") else "!"
    elif src_last == "…":
        end_mark = "…"
    else:
        end_mark = _default_period_for_lang(tgt_code)

    if tgt_code == "fr" and end_mark in ("?", "!"):
        return f"{cleaned} {end_mark}"
    return f"{cleaned}{end_mark}"


# Couleurs et palettes du style "Sous titre Labyrinthe"
LABYRINTHE_FONT_FILE = "SpecialElite-Regular.ttf"
LABYRINTHE_FONT_NAME = "Special Elite"
LABYRINTHE_BG_HEX = "F6EBD5"  # Fond beige crème / parchemin clair
LABYRINTHE_FG_HEX = "4E3524"  # Texte marron foncé / sépia

# Libellé affiché -> (fond hex RRGGBB, texte hex RRGGBB)
LABYRINTHE_BG_COLORS: dict[str, tuple[str, str]] = {
    "Beige parchemin": (LABYRINTHE_BG_HEX, LABYRINTHE_FG_HEX),
    "Cuivre clair": ("E3B28C", "331E12"),
    "Sable doré": ("EBD6B3", "3E2918"),
    "Ivoire doux": ("FAF6EE", "3E2B1E"),
    "Bronze sombre": ("4E3524", "F6EBD5"),
    "Ardoise nuit": ("242830", "F5EDE0"),
}
LABYRINTHE_BG_DEFAULT = "Beige parchemin"

# Tailles de police de référence (pour PlayResY=288, mises à l'échelle selon la vidéo)
SUBTITLE_FONT_SIZES: dict[str, int] = {
    "Petite (14)": 14,
    "Moyenne (16)": 16,
    "Normale (18)": 18,
    "Grande (21)": 21,
    "Très grande (24)": 24,
}
DEFAULT_FONT_SIZE_LABEL = "Normale (18)"

# Limites (max_cue_chars, max_line) pour l'incrustation MP4 selon la taille
FONT_SIZE_WRAP_LIMITS: dict[int, tuple[int, int]] = {
    14: (100, 50),
    16: (92, 46),
    18: (84, 42),
    21: (72, 36),
    24: (62, 31),
}

# Ratio de taille pour les sous-titres italiens en haut (plus discrets que Labyrinthe)
BILINGUAL_IT_SIZE_RATIO = 0.80


def _resolve_labyrinthe_colors(bg_label: str | None) -> tuple[str, str]:
    if bg_label and bg_label in LABYRINTHE_BG_COLORS:
        return LABYRINTHE_BG_COLORS[bg_label]
    return LABYRINTHE_BG_COLORS[LABYRINTHE_BG_DEFAULT]


def _resolve_font_size_ref(font_size_label: str | None) -> int:
    if font_size_label and font_size_label in SUBTITLE_FONT_SIZES:
        return SUBTITLE_FONT_SIZES[font_size_label]
    return SUBTITLE_FONT_SIZES[DEFAULT_FONT_SIZE_LABEL]


def _wrap_limits_for_font_size(font_size_ref: int) -> tuple[int, int]:
    if font_size_ref in FONT_SIZE_WRAP_LIMITS:
        return FONT_SIZE_WRAP_LIMITS[font_size_ref]
    closest = min(FONT_SIZE_WRAP_LIMITS, key=lambda k: abs(k - font_size_ref))
    return FONT_SIZE_WRAP_LIMITS[closest]


ABBREVIATIONS = {
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "prof.",
    "sr.",
    "jr.",
    "st.",
    "vs.",
    "etc.",
    "e.g.",
    "i.e.",
    "u.s.",
    "u.k.",
    "p.",
    "cf.",
    "m.",
    "mme.",
    "mlle.",
    "av.",
    "bd.",
    "ex.",
    "vol.",
    "ch.",
}

ProgressCallback = Callable[[float, str], None]


class CancelledError(Exception):
    """Levée lorsque l'utilisateur annule le traitement en cours."""


@dataclass
class Sentence:
    start: float
    end: float
    text: str


@dataclass
class ProcessResult:
    source_lang: str
    target_lang: str
    sentence_count: int
    cue_count: int
    srt_path: Path | None
    final_path: Path
    bilingual: bool = False
    bilingual_pair: str | None = None


@dataclass
class SubtitleDraft:
    video_path: Path
    source_lang: str
    target_lang: str
    target_label: str
    output_mode: str
    subtitle_style: str
    bilingual_pair: str | None
    labyrinthe_bg: str
    font_size_label: str
    output_dir: Path | None
    source_sentences: list[Sentence]
    primary_sentences: list[Sentence]
    secondary_sentences: list[Sentence] | None = None


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError("Traitement annulé par l'utilisateur.")


def find_ffmpeg() -> str | None:
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / exe_name)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / exe_name)
    candidates.append(Path(__file__).resolve().parent / exe_name)

    for path in candidates:
        if path.is_file():
            return str(path)
    return shutil.which("ffmpeg")


def find_font(filename: str = LABYRINTHE_FONT_FILE) -> Path | None:
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "fonts" / filename)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "fonts" / filename)
    candidates.append(Path(__file__).resolve().parent / "fonts" / filename)

    for path in candidates:
        if path.is_file():
            return path
    return None


def is_generated_output_file(path: Path) -> bool:
    """Identifie les vidéos déjà générées par le Traducteur pour éviter de les retraduire."""
    name = path.name.lower()
    return bool(_GENERATED_MP4_RE.search(name) or _GENERATED_MKV_RE.search(name))


def list_folder_videos(folder: Path) -> tuple[list[Path], int]:
    """Liste les vidéos au premier niveau d'un dossier (ordre alphabétique), sans les sorties générées."""
    videos: list[Path] = []
    excluded_count = 0
    for item in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
        if not item.is_file():
            continue
        if item.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if is_generated_output_file(item):
            excluded_count += 1
            continue
        videos.append(item.resolve())
    return videos, excluded_count


def load_whisper_model(model_size: str) -> WhisperModel:
    """Charge un modèle Whisper CPU int8 réutilisable sur tout un lot."""
    cpu_threads = max(1, (os.cpu_count() or 4) - 1)
    return WhisperModel(
        model_size,
        device="cpu",
        compute_type="int8",
        cpu_threads=cpu_threads,
    )


def get_video_duration(video_path: Path, ffmpeg: str | None = None) -> float:
    """Retourne la durée vidéo en secondes (utile pour la progression pondérée et l'estimation)."""
    try:
        with av.open(str(video_path)) as container:
            if container.duration is not None and container.duration > 0:
                return float(container.duration) / float(av.time_base)
            v_stream = next((s for s in container.streams if s.type == "video"), None)
            if (
                v_stream is not None
                and v_stream.duration is not None
                and v_stream.time_base is not None
            ):
                dur = float(v_stream.duration * v_stream.time_base)
                if dur > 0:
                    return dur
    except Exception:
        pass

    if ffmpeg:
        try:
            kwargs: dict = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(video_path)], **kwargs
            )
            match = re.search(
                r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", proc.stderr or ""
            )
            if match:
                return (
                    int(match.group(1)) * 3600
                    + int(match.group(2)) * 60
                    + float(match.group(3))
                )
        except Exception:
            pass

    return 0.0


def _join_tokens(tokens: list[dict]) -> str:
    parts: list[str] = []
    for idx, tok in enumerate(tokens):
        word = tok["word"]
        if not word:
            continue
        if idx == 0:
            parts.append(word.lstrip())
        else:
            prev = parts[-1]
            if (
                tok.get("new_segment")
                and not prev.endswith(" ")
                and not word.startswith(" ")
                and word[0] not in ",.!?;:…'\")]}»"
            ):
                parts.append(" " + word)
            else:
                parts.append(word)
    text = "".join(parts)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([,.!?;:…])", r"\1", text)
    return text


def _ends_sentence(word_text: str, next_tok: dict | None, pause_after: float) -> bool:
    cleaned = word_text.strip()
    if not cleaned:
        return False
    bare = re.sub(r'["\'»”\)\]]+$', "", cleaned)
    if not bare:
        return False
    if bare.lower() in ABBREVIATIONS or re.match(r"^\d+\.$", bare):
        return False
    if re.match(r"^[A-ZÀ-ÖØ-Þ]\.$", bare):
        return False
    if bare.endswith("...") or bare.endswith("…"):
        if next_tok is None or pause_after >= 0.6:
            return True
        nxt = next_tok["word"].strip().lstrip("\"'«“([")
        return bool(nxt and nxt[0].isupper())
    return bare[-1] in ".!?。？！"


_DANGLING_END_WORDS: set[str] = {
    # Français
    "et",
    "ou",
    "mais",
    "car",
    "ni",
    "que",
    "qui",
    "dont",
    "de",
    "du",
    "des",
    "à",
    "au",
    "aux",
    "en",
    "dans",
    "sur",
    "sous",
    "pour",
    "par",
    "avec",
    "sans",
    "vers",
    "chez",
    "entre",
    "pendant",
    "durant",
    "depuis",
    "lorsque",
    "quand",
    "parce",
    "le",
    "la",
    "les",
    "un",
    "une",
    "mon",
    "ma",
    "mes",
    "ton",
    "ta",
    "tes",
    "son",
    "sa",
    "ses",
    "notre",
    "nos",
    "votre",
    "vos",
    "leur",
    "leurs",
    "ce",
    "cet",
    "cette",
    "ces",
    "ne",
    "très",
    # Anglais
    "and",
    "or",
    "but",
    "nor",
    "so",
    "for",
    "yet",
    "the",
    "a",
    "an",
    "of",
    "to",
    "in",
    "on",
    "at",
    "by",
    "with",
    "from",
    "into",
    "onto",
    "about",
    "through",
    "during",
    "between",
    "under",
    "over",
    "without",
    "within",
    "that",
    "which",
    "who",
    "whom",
    "whose",
    "where",
    "when",
    "while",
    "because",
    "if",
    "unless",
    "my",
    "your",
    "his",
    "her",
    "its",
    "our",
    "their",
    "this",
    "these",
    "those",
    "very",
    # Italien
    "e",
    "o",
    "ma",
    "però",
    "che",
    "cui",
    "di",
    "del",
    "dello",
    "della",
    "dei",
    "degli",
    "delle",
    "al",
    "allo",
    "alla",
    "ai",
    "agli",
    "alle",
    "da",
    "dal",
    "nel",
    "nella",
    "su",
    "sul",
    "sulla",
    "con",
    "per",
    "tra",
    "fra",
    "il",
    "lo",
    "i",
    "gli",
    "uno",
    "mio",
    "tuo",
    "suo",
    "nostro",
    "vostro",
    "loro",
    "non",
    "molto",
}


def _starts_new_segment_sentence(
    prev_word: str,
    next_tok: dict | None,
    pause_after: float,
    buf_len: int,
) -> bool:
    """Coupe entre deux segments Whisper quand une nouvelle phrase (majuscule) démarre sans point."""
    if next_tok is None or not next_tok.get("new_segment") or buf_len < 3:
        return False
    prev_clean = prev_word.strip()
    if not prev_clean or prev_clean.endswith((",", ";", ":", "—", "–", "-", "'", "’")):
        return False
    nxt_clean = next_tok["word"].strip().lstrip("\"'«“‘([「『")
    if not nxt_clean or not nxt_clean[0].isupper():
        return False
    prev_lower = prev_clean.strip("\"'«“‘»”’()[]").lower()
    if pause_after < 0.5 and prev_lower in _DANGLING_END_WORDS:
        return False
    return True


def reconstruct_sentences(words: list[dict]) -> list[Sentence]:
    """Regroupe les mots horodatés en phrases complètes."""
    if not words:
        return []

    sentences: list[Sentence] = []
    buf: list[dict] = []

    for i, tok in enumerate(words):
        buf.append(tok)
        next_tok = words[i + 1] if i + 1 < len(words) else None
        pause_after = (next_tok["start"] - tok["end"]) if next_tok else 999.0

        should_flush = False
        if next_tok is None:
            should_flush = True
        elif _ends_sentence(tok["word"], next_tok, pause_after):
            should_flush = True
        elif _starts_new_segment_sentence(tok["word"], next_tok, pause_after, len(buf)):
            should_flush = True
        elif pause_after >= 1.8 and len(buf) >= 3:
            should_flush = True
        elif len(buf) >= 45 and (
            tok["word"].strip().endswith((",", ";", ":", "—")) or pause_after >= 0.45
        ):
            should_flush = True
        elif len(buf) >= 65:
            should_flush = True

        if should_flush:
            text = _join_tokens(buf)
            if text:
                start = max(0.0, float(buf[0]["start"]))
                end = max(start + 0.25, float(buf[-1]["end"]))
                sentences.append(Sentence(start=start, end=end, text=text))
            buf = []

    for i in range(len(sentences) - 1):
        if sentences[i].end > sentences[i + 1].start - 0.02:
            sentences[i].end = max(
                sentences[i].start + 0.15, sentences[i + 1].start - 0.02
            )
    return sentences


def _find_installed_translation(src: str, tgt: str):
    installed = argostranslate.translate.get_installed_languages()
    src_lang = next((l for l in installed if l.code == src), None)
    tgt_lang = next((l for l in installed if l.code == tgt), None)
    if src_lang and tgt_lang:
        try:
            translation = src_lang.get_translation(tgt_lang)
            if translation is not None:
                return translation
        except Exception:
            pass
    return None


def _install_argos_package(
    from_code: str,
    to_code: str,
    available_packages: list,
    status_cb: Callable[[str], None],
) -> bool:
    pkg = next(
        (
            p
            for p in available_packages
            if p.from_code == from_code and p.to_code == to_code
        ),
        None,
    )
    if not pkg:
        return False
    status_cb(f"Téléchargement du pack {from_code} → {to_code} (1re fois uniquement)…")
    path = pkg.download()
    argostranslate.package.install_from_path(path)
    return True


def ensure_argos_translation(src: str, tgt: str, status_cb: Callable[[str], None]):
    if src == tgt:
        return None
    translation = _find_installed_translation(src, tgt)
    if translation is not None:
        return translation

    status_cb("Vérification des packs de langues hors-ligne…")
    argostranslate.package.update_package_index()
    available = argostranslate.package.get_available_packages()

    if not _install_argos_package(src, tgt, available, status_cb):
        if src != "en" and _find_installed_translation(src, "en") is None:
            _install_argos_package(src, "en", available, status_cb)
        if tgt != "en" and _find_installed_translation("en", tgt) is None:
            _install_argos_package("en", tgt, available, status_cb)

    translation = _find_installed_translation(src, tgt)
    if translation is None:
        raise RuntimeError(
            f"Aucun pack de traduction hors-ligne trouvé pour « {src} » → « {tgt} »."
        )
    return translation


def get_models_dir() -> Path:
    """Dossier local (hors exécutable) où sont stockés les modèles NLLB-200."""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent
    models_dir = base / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    return models_dir


class _NllbTranslator:
    def __init__(
        self,
        model_dir: Path,
        sp_model_path: Path,
        cpu_threads: int,
    ) -> None:
        try:
            import ctranslate2
            import sentencepiece as spm
        except Exception as exc:
            raise RuntimeError(
                "Les bibliothèques ctranslate2 / sentencepiece sont requises pour NLLB-200.\n"
                f"Détail : {exc}"
            ) from exc

        self.sp = spm.SentencePieceProcessor()
        self.sp.load(str(sp_model_path))
        self.translator = ctranslate2.Translator(
            str(model_dir),
            device="cpu",
            compute_type="int8",
            intra_threads=cpu_threads,
        )

    def translate_batch(
        self,
        texts: list[str],
        src_flores: str,
        tgt_flores: str,
        beam_size: int = 4,
    ) -> list[str]:
        if not texts:
            return []
        cleaned = [re.sub(r"\s+", " ", t).strip() for t in texts]
        source_tokens = [
            [src_flores] + self.sp.encode(t, out_type=str) + ["</s>"] for t in cleaned
        ]
        target_prefix = [[tgt_flores]] * len(cleaned)
        results = self.translator.translate_batch(
            source_tokens,
            target_prefix=target_prefix,
            beam_size=beam_size,
            max_decoding_length=512,
            repetition_penalty=1.05,
        )
        outputs: list[str] = []
        skip_tokens = {tgt_flores, "</s>", "<s>", "<pad>"}
        for orig, res in zip(cleaned, results):
            hyp = list(res.hypotheses[0]) if res.hypotheses else []
            hyp = [tok for tok in hyp if tok not in skip_tokens]
            decoded = self.sp.decode(hyp).strip()
            outputs.append(decoded or orig)
        return outputs


def _find_local_sp_model(model_dir: Path) -> Path | None:
    for name in (
        "sentencepiece.bpe.model",
        "flores200_sacrebleu_tokenizer_spm.model",
    ):
        cand = model_dir / name
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    for cand in sorted(model_dir.glob("*.model")):
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    return None


def _download_nllb_tokenizer(
    model_dir: Path,
    repo_id: str,
    status_cb: Callable[[str], None],
) -> Path:
    local_sp = _find_local_sp_model(model_dir)
    if local_sp is not None:
        return local_sp

    from huggingface_hub import hf_hub_download

    status_cb("Téléchargement du tokenizer NLLB-200 (1re fois uniquement)…")
    candidates = [
        (repo_id, "sentencepiece.bpe.model"),
        (repo_id, "flores200_sacrebleu_tokenizer_spm.model"),
        ("facebook/nllb-200-distilled-600M", "sentencepiece.bpe.model"),
        (
            "JustFrederik/nllb-200-distilled-600M-ct2-int8",
            "sentencepiece.bpe.model",
        ),
    ]
    last_err: Exception | None = None
    for tok_repo, tok_file in candidates:
        try:
            downloaded = Path(
                hf_hub_download(
                    repo_id=tok_repo,
                    filename=tok_file,
                    local_dir=str(model_dir),
                )
            )
            if downloaded.is_file() and downloaded.stat().st_size > 0:
                return downloaded
        except Exception as exc:
            last_err = exc
    raise RuntimeError(
        "Impossible de télécharger le tokenizer SentencePiece pour NLLB-200."
        + (f"\nDétail : {last_err}" if last_err else "")
    )


def ensure_nllb_translator(
    engine_label: str,
    status_cb: Callable[[str], None],
    cancel_event: threading.Event | None = None,
    translator_cache: dict[tuple[str, str], object] | None = None,
) -> _NllbTranslator:
    cache_key = ("__nllb__", engine_label)
    if translator_cache is not None and cache_key in translator_cache:
        return translator_cache[cache_key]  # type: ignore[return-value]

    folder_name, repo_id = NLLB_MODELS[engine_label]
    model_dir = get_models_dir() / folder_name
    model_bin = model_dir / "model.bin"

    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    if not (model_bin.is_file() and model_bin.stat().st_size > 0):
        _check_cancel(cancel_event)
        status_cb(f"Téléchargement de {engine_label} (1re fois uniquement, patientez)…")
        model_dir.mkdir(parents=True, exist_ok=True)
        try:
            from huggingface_hub import snapshot_download

            snapshot_download(
                repo_id=repo_id,
                local_dir=str(model_dir),
                allow_patterns=["*.bin", "*.json", "*.txt", "*.model"],
            )
        except Exception as exc:
            raise RuntimeError(
                f"Impossible de télécharger {engine_label} ({repo_id}).\n"
                "Vérifiez votre connexion Internet (requis uniquement la 1re fois) "
                "ou sélectionnez le moteur « Argos (rapide) ».\n"
                f"Détail : {exc}"
            ) from exc

    _check_cancel(cancel_event)
    sp_path = _download_nllb_tokenizer(model_dir, repo_id, status_cb)
    _check_cancel(cancel_event)

    status_cb(f"Chargement du modèle {engine_label} en mémoire…")
    cpu_threads = max(1, (os.cpu_count() or 4) - 1)
    nllb = _NllbTranslator(
        model_dir=model_dir,
        sp_model_path=sp_path,
        cpu_threads=cpu_threads,
    )
    if translator_cache is not None:
        translator_cache[cache_key] = nllb
    return nllb


def _translate_sentences(
    sentences: list[Sentence],
    src_code: str,
    tgt_code: str,
    progress_cb: ProgressCallback,
    cancel_event: threading.Event | None,
    p_start: float,
    p_end: float,
    label_prefix: str,
    translator_cache: dict[tuple[str, str], object] | None = None,
    translation_engine: str = ENGINE_ARGOS,
) -> list[Sentence]:
    if src_code == tgt_code:
        progress_cb(p_end, f"{label_prefix} : même langue détectée, texte conservé…")
        return [Sentence(s.start, s.end, s.text) for s in sentences]

    total = len(sentences)
    if translation_engine in NLLB_MODELS:
        src_flores = FLORES_CODES.get(src_code)
        tgt_flores = FLORES_CODES.get(tgt_code)
        if not src_flores or not tgt_flores:
            raise RuntimeError(
                f"Paire non prise en charge par NLLB-200 ({src_code} → {tgt_code}). "
                "Sélectionnez explicitement la langue audio ou utilisez Argos."
            )
        nllb = ensure_nllb_translator(
            engine_label=translation_engine,
            status_cb=lambda msg: progress_cb(p_start, msg),
            cancel_event=cancel_event,
            translator_cache=translator_cache,
        )
        translated: list[Sentence] = []
        batch_size = 8
        for start_i in range(0, total, batch_size):
            _check_cancel(cancel_event)
            chunk = sentences[start_i : start_i + batch_size]
            out_texts = nllb.translate_batch(
                [s.text for s in chunk],
                src_flores=src_flores,
                tgt_flores=tgt_flores,
            )
            for sent, t_text in zip(chunk, out_texts):
                final_text = _restore_terminal_punctuation(
                    sent.text, t_text or sent.text, tgt_code
                )
                translated.append(Sentence(sent.start, sent.end, final_text))
            done = min(total, start_i + len(chunk))
            ratio = done / max(1, total)
            progress_cb(
                p_start + ratio * (p_end - p_start),
                f"{label_prefix} (NLLB) : {done} / {total}…",
            )
        return translated

    cache_key = (src_code, tgt_code)
    translator = (
        translator_cache.get(cache_key) if translator_cache is not None else None
    )
    if translator is None:
        translator = ensure_argos_translation(
            src_code, tgt_code, lambda msg: progress_cb(p_start, msg)
        )
        if translator_cache is not None:
            translator_cache[cache_key] = translator

    translated = []
    for idx, sent in enumerate(sentences, start=1):
        _check_cancel(cancel_event)
        translated_text = translator.translate(sent.text).strip()
        final_text = _restore_terminal_punctuation(
            sent.text, translated_text or sent.text, tgt_code
        )
        translated.append(Sentence(sent.start, sent.end, final_text))
        ratio = idx / max(1, total)
        progress_cb(
            p_start + ratio * (p_end - p_start),
            f"{label_prefix} : {idx} / {total}…",
        )
    return translated


def _find_split_index(text: str) -> int | None:
    length = len(text)
    mid = length / 2
    lo = int(length * 0.25)
    hi = int(length * 0.75)

    def closest(candidates: list[int]) -> int | None:
        valid = [pos for pos in candidates if lo <= pos <= hi]
        return min(valid, key=lambda p: abs(p - mid)) if valid else None

    idx = closest([m.end() for m in re.finditer(r"[.!?;:…—]\s+", text)])
    if idx is not None:
        return idx
    idx = closest([m.end() for m in re.finditer(r",\s+", text)])
    if idx is not None:
        return idx
    conj_pattern = (
        r"\s+(?:et|mais|que|qui|parce que|donc|car|ou|puis|"
        r"and|but|because|so|which|that|or)\s+"
    )
    idx = closest([m.start() for m in re.finditer(conj_pattern, text, re.IGNORECASE)])
    if idx is not None:
        return idx
    spaces = [m.start() for m in re.finditer(r"\s+", text)]
    return min(spaces, key=lambda p: abs(p - mid)) if spaces else None


def _chunk_text(text: str, max_chars: int = 84) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    idx = _find_split_index(text)
    if idx is None or idx <= 0 or idx >= len(text) - 1:
        return [text]
    left = text[:idx].strip()
    right = text[idx:].strip()
    if not left or not right or left == text or right == text:
        return [text]
    return _chunk_text(left, max_chars) + _chunk_text(right, max_chars)


def wrap_two_lines(text: str, max_line: int = 42) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_line:
        return text
    words = text.split(" ")
    if len(words) == 1:
        return text

    best_idx = 1
    best_score = float("inf")
    for i in range(1, len(words)):
        left = " ".join(words[:i])
        right = " ".join(words[i:])
        overflow = max(0, len(left) - max_line) + max(0, len(right) - max_line)
        balance = abs(len(left) - len(right))
        punct_bonus = -8 if left.endswith((",", ";", ":", "—", "-")) else 0
        orphan_penalty = (
            15 if len(words[i - 1]) <= 2 and not left.endswith((",", ";", ":")) else 0
        )
        score = overflow * 100 + balance + punct_bonus + orphan_penalty
        if score < best_score:
            best_score = score
            best_idx = i

    return " ".join(words[:best_idx]) + "\n" + " ".join(words[best_idx:])


def build_srt_entries(
    sentences: list[Sentence], max_cue_chars: int = 84, max_line: int = 42
) -> list[Sentence]:
    entries: list[Sentence] = []
    for sent in sentences:
        chunks = _chunk_text(sent.text, max_chars=max_cue_chars)
        if not chunks:
            continue
        if len(chunks) == 1:
            entries.append(
                Sentence(sent.start, sent.end, wrap_two_lines(chunks[0], max_line))
            )
            continue

        total_chars = sum(len(c) for c in chunks) or 1
        total_dur = max(0.4 * len(chunks), sent.end - sent.start)
        cursor = sent.start

        for idx, chunk in enumerate(chunks):
            weight = len(chunk) / total_chars
            dur = total_dur * weight
            cue_start = cursor
            cue_end = (
                max(cue_start + 0.3, sent.end)
                if idx == len(chunks) - 1
                else cue_start + max(0.3, dur - 0.02)
            )
            entries.append(
                Sentence(cue_start, cue_end, wrap_two_lines(chunk, max_line))
            )
            cursor = cue_end + 0.02

    for i in range(len(entries) - 1):
        if entries[i].end > entries[i + 1].start - 0.02:
            entries[i].end = max(entries[i].start + 0.15, entries[i + 1].start - 0.02)
    return entries


def format_srt_time(seconds: float) -> str:
    total_ms = int(round(max(0.0, seconds) * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def format_ass_time(seconds: float) -> str:
    total_cs = int(round(max(0.0, seconds) * 100))
    hours, rem = divmod(total_cs, 360_000)
    minutes, rem = divmod(rem, 6_000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def write_srt(entries: list[Sentence], out_path: Path) -> None:
    lines: list[str] = []
    for idx, entry in enumerate(entries, start=1):
        lines.append(
            f"{idx}\n"
            f"{format_srt_time(entry.start)} --> {format_srt_time(entry.end)}\n"
            f"{entry.text}\n"
        )
    out_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def _hex_to_ass_bgr(hex_rgb: str) -> str:
    h = hex_rgb.lstrip("#")
    return f"{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def _escape_ass_text(text: str) -> str:
    text = text.replace("{", "(").replace("}", ")").replace("\\", "/")
    return re.sub(r"(?<=\w)'", "’", text)


def _build_stepped_box_path(rects: list[tuple[int, int, int, int]]) -> str:
    """Construit un polygone vectoriel ASS continu pour 1 ou plusieurs lignes."""
    pts: list[tuple[int, int]] = []
    for _xl, xr, yt, yb in rects:
        pts.append((xr, yt))
        pts.append((xr, yb))
    for xl, _xr, yt, yb in reversed(rects):
        pts.append((xl, yb))
        pts.append((xl, yt))

    dedup: list[tuple[int, int]] = []
    for p in pts:
        if not dedup or dedup[-1] != p:
            dedup.append(p)
    if len(dedup) > 1 and dedup[0] == dedup[-1]:
        dedup.pop()

    x0, y0 = dedup[0]
    rest = " ".join(f"{x} {y}" for x, y in dedup[1:])
    return f"m {x0} {y0} l {rest}"


def _build_labyrinthe_events(
    entries: list[Sentence],
    play_x: int,
    play_y: int,
    base_fs: int,
    margin_v: int,
    font_path: Path,
    bg_bgr: str,
    fg_bgr: str,
) -> list[str]:
    probe_font = ImageFont.truetype(str(font_path), 1000)
    ascent, descent = probe_font.getmetrics()
    pil_scale = 1000.0 / max(1, ascent + descent)
    font_cache: dict[int, ImageFont.FreeTypeFont] = {}

    def get_pil_font(ass_fs: int) -> ImageFont.FreeTypeFont:
        if ass_fs not in font_cache:
            pil_size = max(10, int(round(ass_fs * pil_scale)))
            font_cache[ass_fs] = ImageFont.truetype(str(font_path), pil_size)
        return font_cache[ass_fs]

    cx_i = int(round(play_x / 2.0))
    max_allowed_w = play_x * 0.88
    events: list[str] = []

    for entry in entries:
        raw_lines = [ln.strip() for ln in entry.text.splitlines() if ln.strip()]
        if not raw_lines:
            continue

        clean_lines = [_escape_ass_text(ln) for ln in raw_lines]
        cue_fs = base_fs
        pil_font = get_pil_font(cue_fs)
        pad_x = max(8, int(round(cue_fs * 0.36)))
        widest = max(pil_font.getlength(ln) for ln in clean_lines) * 1.15 + 2 * pad_x

        if widest > max_allowed_w:
            ratio = max_allowed_w / widest
            cue_fs = max(14, int(cue_fs * ratio))
            pad_x = max(6, int(round(cue_fs * 0.36)))

        pad_y = max(4, int(round(cue_fs * 0.17)))
        line_step = max(cue_fs, int(round(cue_fs * 1.02)))
        n = len(clean_lines)
        max_block_h = play_y * 0.32
        est_block_h = (n - 1) * line_step + cue_fs + 2 * pad_y
        if est_block_h > max_block_h:
            cue_fs = max(14, int(cue_fs * (max_block_h / est_block_h)))
            pad_x = max(6, int(round(cue_fs * 0.36)))
            pad_y = max(4, int(round(cue_fs * 0.17)))
            line_step = max(cue_fs, int(round(cue_fs * 1.02)))

        cy_last = play_y - margin_v - (cue_fs / 2.0) - pad_y
        centers_y = [cy_last - (n - 1 - i) * line_step for i in range(n)]
        start_s = format_ass_time(entry.start)
        end_s = format_ass_time(entry.end)

        # Calque 0 : boîtes beiges chevauchantes (aucune fente entre les lignes)
        for ln, cy in zip(clean_lines, centers_y):
            cy_i = int(round(cy))
            events.append(
                f"Dialogue: 0,{start_s},{end_s},LabBox,,0,0,0,,"
                f"{{\\an5\\pos({cx_i},{cy_i})\\fs{cue_fs}\\xbord{pad_x}\\ybord{pad_y}\\shad0"
                f"\\1c&H{bg_bgr}&\\3c&H{bg_bgr}&\\4c&H{bg_bgr}&}}{ln}"
            )
        # Calque 1 : texte sépia centré exactement aux mêmes coordonnées
        for ln, cy in zip(clean_lines, centers_y):
            cy_i = int(round(cy))
            events.append(
                f"Dialogue: 1,{start_s},{end_s},LabText,,0,0,0,,"
                f"{{\\an5\\pos({cx_i},{cy_i})\\fs{cue_fs}\\bord0\\shad0"
                f"\\1c&H{fg_bgr}&}}{ln}"
            )

    return events


def write_labyrinthe_ass(
    entries: list[Sentence],
    out_path: Path,
    video_w: int,
    video_h: int,
    font_path: Path,
    font_size_ref: int = 18,
    bg_hex: str = LABYRINTHE_BG_HEX,
    fg_hex: str = LABYRINTHE_FG_HEX,
) -> None:
    """Génère un fichier .ass avec encadré plein en escalier rendu directement par libass."""
    play_x = max(320, int(video_w))
    play_y = max(240, int(video_h))

    # Évite une taille démesurée sur les vidéos verticales (ex. 9:16)
    ref_h = min(play_y, int(round(play_x * 0.90)))
    base_fs = max(14, int(round(ref_h * (font_size_ref / 288.0))))
    margin_v = max(16, int(round(play_y * (20.0 / 288.0))))
    base_pad_y = max(4, int(round(base_fs * 0.17)))

    bg_bgr = _hex_to_ass_bgr(bg_hex)
    fg_bgr = _hex_to_ass_bgr(fg_hex)

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_x}",
        f"PlayResY: {play_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: LabBox,{LABYRINTHE_FONT_NAME},{base_fs},&H00{bg_bgr},&H00{bg_bgr},"
        f"&H00{bg_bgr},&H00{bg_bgr},0,0,0,0,100,100,0,0,3,{base_pad_y},0,5,0,0,0,1",
        f"Style: LabText,{LABYRINTHE_FONT_NAME},{base_fs},&H00{fg_bgr},&H00{fg_bgr},"
        "&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    events = _build_labyrinthe_events(
        entries=entries,
        play_x=play_x,
        play_y=play_y,
        base_fs=base_fs,
        margin_v=margin_v,
        font_path=font_path,
        bg_bgr=bg_bgr,
        fg_bgr=fg_bgr,
    )
    out_path.write_text(
        "\n".join(header + events) + "\n", encoding="utf-8", newline="\n"
    )


def _estimate_line_width(text: str, ass_fs: int) -> float:
    units = 0.0
    for ch in text:
        if ch in "iljtf!.,:;'’| ":
            units += 0.52
        elif ch in "mwMW@%":
            units += 1.32
        elif ch.isupper():
            units += 1.15
        else:
            units += 0.96
    # Marge de sécurité compatible Arial (Windows) et DejaVu/Liberation Sans (Linux)
    return units * 0.60 * (ass_fs * 0.88)


def _build_classic_events(
    entries: list[Sentence],
    style_name: str,
    play_x: int,
    base_fs: int,
    layer: int = 0,
    align_tag: str = "",
    play_y: int | None = None,
) -> list[str]:
    max_allowed_w = play_x * 0.90
    events: list[str] = []

    for entry in entries:
        raw_lines = [ln.strip() for ln in entry.text.splitlines() if ln.strip()]
        if not raw_lines:
            continue

        clean_lines = [_escape_ass_text(ln) for ln in raw_lines]
        cue_fs = base_fs
        widest = max(_estimate_line_width(ln, cue_fs) for ln in clean_lines)

        # Réduit légèrement le bloc si une ligne risque de dépasser 90 % de la largeur
        if widest > max_allowed_w:
            cue_fs = max(12, int(cue_fs * (max_allowed_w / widest)))
        if play_y is not None:
            max_block_h = play_y * 0.30
            est_h = len(clean_lines) * cue_fs * 1.15
            if est_h > max_block_h:
                cue_fs = max(12, int(cue_fs * (max_block_h / est_h)))

        outline = max(1.0, round(cue_fs * 0.08, 1))
        shadow = max(0.8, round(cue_fs * 0.04, 1))
        joined = r"\N".join(clean_lines)
        start_s = format_ass_time(entry.start)
        end_s = format_ass_time(entry.end)

        events.append(
            f"Dialogue: {layer},{start_s},{end_s},{style_name},,0,0,0,,"
            f"{{{align_tag}\\fs{cue_fs}\\bord{outline:.1f}\\shad{shadow:.1f}}}{joined}"
        )

    return events


def write_classic_ass(
    entries: list[Sentence],
    out_path: Path,
    video_w: int,
    video_h: int,
    font_size_ref: int = 18,
) -> None:
    """Génère un fichier .ass classique (texte blanc, contour noir) adapté au format vidéo."""
    play_x = max(320, int(video_w))
    play_y = max(240, int(video_h))

    ref_h = min(play_y, int(round(play_x * 0.78)))
    base_fs = max(14, int(round(ref_h * (font_size_ref / 288.0))))
    margin_v = max(16, int(round(play_y * (20.0 / 288.0))))
    base_outline = max(1.0, round(base_fs * 0.08, 1))
    base_shadow = max(0.8, round(base_fs * 0.04, 1))

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_x}",
        f"PlayResY: {play_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: ClassicWhite,Arial,{base_fs},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,{base_outline:.1f},{base_shadow:.1f},"
        f"2,16,16,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    events = _build_classic_events(
        entries=entries,
        style_name="ClassicWhite",
        play_x=play_x,
        base_fs=base_fs,
        layer=0,
        align_tag="",
        play_y=play_y,
    )
    out_path.write_text(
        "\n".join(header + events) + "\n", encoding="utf-8", newline="\n"
    )


def write_bilingual_fr_it_ass(
    fr_entries: list[Sentence],
    it_entries: list[Sentence],
    out_path: Path,
    video_w: int,
    video_h: int,
    font_path: Path,
    font_size_ref: int = 18,
    it_size_ratio: float = BILINGUAL_IT_SIZE_RATIO,
    bg_hex: str = LABYRINTHE_BG_HEX,
    fg_hex: str = LABYRINTHE_FG_HEX,
) -> None:
    """Génère un .ass bilingue : FR/EN Labyrinthe en bas + IT Classique blanc discret en haut."""
    play_x = max(320, int(video_w))
    play_y = max(240, int(video_h))

    fr_ref_h = min(play_y, int(round(play_x * 0.90)))
    fr_base_fs = max(14, int(round(fr_ref_h * (font_size_ref / 288.0))))
    margin_v = max(16, int(round(play_y * (20.0 / 288.0))))
    base_pad_y = max(4, int(round(fr_base_fs * 0.17)))

    # Taille italienne volontairement un peu plus discrète que le Labyrinthe en bas
    it_base_fs = max(12, int(round(fr_base_fs * it_size_ratio)))
    it_outline = max(1.0, round(it_base_fs * 0.08, 1))
    it_shadow = max(0.8, round(it_base_fs * 0.04, 1))

    bg_bgr = _hex_to_ass_bgr(bg_hex)
    fg_bgr = _hex_to_ass_bgr(fg_hex)

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_x}",
        f"PlayResY: {play_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: LabBox,{LABYRINTHE_FONT_NAME},{fr_base_fs},&H00{bg_bgr},&H00{bg_bgr},"
        f"&H00{bg_bgr},&H00{bg_bgr},0,0,0,0,100,100,0,0,3,{base_pad_y},0,5,0,0,0,1",
        f"Style: LabText,{LABYRINTHE_FONT_NAME},{fr_base_fs},&H00{fg_bgr},&H00{fg_bgr},"
        "&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1",
        f"Style: ClassicTopIT,Arial,{it_base_fs},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,{it_outline:.1f},{it_shadow:.1f},"
        f"8,16,16,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    fr_events = _build_labyrinthe_events(
        entries=fr_entries,
        play_x=play_x,
        play_y=play_y,
        base_fs=fr_base_fs,
        margin_v=margin_v,
        font_path=font_path,
        bg_bgr=bg_bgr,
        fg_bgr=fg_bgr,
    )
    it_events = _build_classic_events(
        entries=it_entries,
        style_name="ClassicTopIT",
        play_x=play_x,
        base_fs=it_base_fs,
        layer=2,
        align_tag=r"\an8",
        play_y=play_y,
    )

    out_path.write_text(
        "\n".join(header + fr_events + it_events) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _even_dim(val: float) -> int:
    return max(2, int(round(val / 2.0 + 1e-6)) * 2)


def get_video_dimensions(
    video_path: Path, ffmpeg: str | None = None
) -> tuple[int, int]:
    """Détecte largeur x hauteur affichées en pixels carrés (Display Matrix et SAR inclus)."""
    if ffmpeg:
        try:
            kwargs: dict = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-i", str(video_path)], **kwargs
            )
            stderr = proc.stderr or ""
            blocks = re.findall(
                r"Stream #\d+:\d+[^\n]*Video:.*?(?=\n\s*Stream #|\n\s*At least one|\Z)",
                stderr,
                re.S,
            )
            v_block = next(
                (
                    b
                    for b in blocks
                    if "(attached pic)" not in b.splitlines()[0].lower()
                ),
                stderr,
            )
            size_match = re.search(r",\s*(\d{2,5})x(\d{2,5})(?=[\s,\[])", v_block)
            if size_match:
                w, h = float(size_match.group(1)), float(size_match.group(2))
                sar_match = re.search(r"SAR\s+(\d+):(\d+)", v_block)
                if sar_match:
                    sar_n, sar_d = int(sar_match.group(1)), int(sar_match.group(2))
                    if sar_n > 0 and sar_d > 0 and sar_n != sar_d:
                        if sar_n > sar_d:
                            w = w * sar_n / sar_d
                        else:
                            h = h * sar_d / sar_n

                rot = 0.0
                dm_match = re.search(
                    r"display\s*matrix:\s*rotation of\s*([+-]?\d+(?:\.\d+)?)\s*degrees",
                    v_block,
                    re.IGNORECASE,
                )
                if dm_match:
                    rot = float(dm_match.group(1))
                else:
                    rot_match = re.search(
                        r"\brotate\s*:\s*([+-]?\d+(?:\.\d+)?)", v_block
                    )
                    if rot_match:
                        rot = float(rot_match.group(1))

                if abs(int(round(rot))) % 180 == 90:
                    w, h = h, w
                return _even_dim(w), _even_dim(h)
        except Exception:
            pass

    try:
        with av.open(str(video_path)) as container:
            v_stream = next((s for s in container.streams if s.type == "video"), None)
            if v_stream is not None:
                w = int(v_stream.codec_context.width or v_stream.width or 0)
                h = int(v_stream.codec_context.height or v_stream.height or 0)
                if w > 0 and h > 0:
                    return _even_dim(w), _even_dim(h)
    except Exception:
        pass

    return 1920, 1080


def _run_ffmpeg(
    cmd: list[str],
    cwd: str | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    # Utilise un fichier temporaire pour stderr afin d'éviter tout blocage de pipe
    with tempfile.TemporaryFile(mode="w+b") as err_file:
        kwargs: dict = {
            "stdout": subprocess.DEVNULL,
            "stderr": err_file,
        }
        if cwd:
            kwargs["cwd"] = cwd
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **kwargs)
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                raise CancelledError("Encodage FFmpeg annulé par l'utilisateur.")
            time.sleep(0.2)

        if proc.returncode != 0:
            err_file.seek(0)
            stderr_text = err_file.read().decode("utf-8", errors="replace")
            tail = stderr_text.strip()[-500:]
            raise RuntimeError(f"Erreur FFmpeg :\n{tail}")


def _safe_output_path(
    video_path: Path, suffix: str, output_dir: Path | None = None
) -> Path:
    base_dir = output_dir.resolve() if output_dir is not None else video_path.parent
    candidate = base_dir / f"{video_path.stem}{suffix}"
    if candidate.resolve() == video_path.resolve():
        candidate = base_dir / f"{video_path.stem}_sous-titres{suffix}"
    return candidate


def expected_output_path(
    video_path: Path,
    target_label: str,
    output_mode: str,
    bilingual_fr_it: bool = False,
    output_dir: Path | None = None,
    bilingual_pair: str | None = None,
) -> Path:
    """Calcule le chemin exact du fichier final produit pour un jeu de réglages."""
    active_pair = bilingual_pair or (BILINGUAL_FR_IT if bilingual_fr_it else None)
    if active_pair is not None:
        if active_pair not in BILINGUAL_PAIRS:
            raise ValueError(f"Mode bilingue inconnu : {active_pair}")
        return _safe_output_path(
            video_path, BILINGUAL_PAIRS[active_pair][4], output_dir
        )
    tgt_code = LANGUAGES[target_label][0]
    if output_mode == "MKV activable":
        return _safe_output_path(video_path, f".{tgt_code}.mkv", output_dir)
    if output_mode == "MP4 incrusté":
        return _safe_output_path(video_path, f".{tgt_code}.sous-titres.mp4", output_dir)
    return _safe_output_path(video_path, f".{tgt_code}.srt", output_dir)


def mux_softsub_mkv(
    ffmpeg: str,
    video_path: Path,
    srt_path: Path,
    out_mkv: Path,
    iso3: str,
    label: str,
    cancel_event: threading.Event | None = None,
) -> None:
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(video_path.resolve()),
        "-i",
        str(srt_path.resolve()),
        "-map",
        "0:v",
        "-map",
        "0:a?",
        "-map",
        "1:0",
        "-c",
        "copy",
        "-c:s",
        "srt",
        "-metadata:s:s:0",
        f"language={iso3}",
        "-metadata:s:s:0",
        f"title={label}",
        "-disposition:s:0",
        "default",
        str(out_mkv.resolve()),
    ]
    try:
        _run_ffmpeg(cmd, cancel_event=cancel_event)
    except CancelledError:
        out_mkv.unlink(missing_ok=True)
        raise


def burn_hardsub_mp4(
    ffmpeg: str,
    video_path: Path,
    srt_path: Path,
    entries: list[Sentence],
    out_mp4: Path,
    subtitle_style: str,
    cancel_event: threading.Event | None = None,
    labyrinthe_bg: str = LABYRINTHE_BG_DEFAULT,
    font_size_ref: int = 18,
) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        video_w, video_h = get_video_dimensions(video_path, ffmpeg)

        if subtitle_style == STYLE_LABYRINTHE:
            font_path = find_font(LABYRINTHE_FONT_FILE)
            if font_path is None:
                raise FileNotFoundError(
                    f"Police introuvable : fonts/{LABYRINTHE_FONT_FILE}\n"
                    "Placez ce fichier dans le dossier fonts/ à côté du logiciel "
                    "ou choisissez le style « Classique blanc »."
                )
            fonts_dir = tmp_dir / "fonts"
            fonts_dir.mkdir(exist_ok=True)
            tmp_font = fonts_dir / LABYRINTHE_FONT_FILE
            shutil.copyfile(font_path, tmp_font)

            tmp_ass = tmp_dir / "translated.ass"
            bg_hex, fg_hex = _resolve_labyrinthe_colors(labyrinthe_bg)
            write_labyrinthe_ass(
                entries=entries,
                out_path=tmp_ass,
                video_w=video_w,
                video_h=video_h,
                font_path=tmp_font,
                font_size_ref=font_size_ref,
                bg_hex=bg_hex,
                fg_hex=fg_hex,
            )
            vf_filter = (
                f"scale={video_w}:{video_h},setsar=1,ass=translated.ass:fontsdir=fonts"
            )
        else:
            tmp_ass = tmp_dir / "translated.ass"
            write_classic_ass(
                entries=entries,
                out_path=tmp_ass,
                video_w=video_w,
                video_h=video_h,
                font_size_ref=font_size_ref,
            )
            vf_filter = f"scale={video_w}:{video_h},setsar=1,ass=translated.ass"

        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path.resolve()),
            "-vf",
            vf_filter,
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(out_mp4.resolve()),
        ]
        try:
            _run_ffmpeg(cmd, cwd=str(tmp_dir), cancel_event=cancel_event)
        except CancelledError:
            out_mp4.unlink(missing_ok=True)
            raise


def burn_bilingual_fr_it_mp4(
    ffmpeg: str,
    video_path: Path,
    fr_entries: list[Sentence],
    it_entries: list[Sentence],
    out_mp4: Path,
    cancel_event: threading.Event | None = None,
    labyrinthe_bg: str = LABYRINTHE_BG_DEFAULT,
    font_size_ref: int = 18,
) -> None:
    """Incruste FR (Labyrinthe, bas) et IT (Classique blanc discret, haut) en une passe FFmpeg."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        video_w, video_h = get_video_dimensions(video_path, ffmpeg)

        font_path = find_font(LABYRINTHE_FONT_FILE)
        if font_path is None:
            raise FileNotFoundError(
                f"Police introuvable : fonts/{LABYRINTHE_FONT_FILE}\n"
                "Placez ce fichier dans le dossier fonts/ à côté du logiciel."
            )

        fonts_dir = tmp_dir / "fonts"
        fonts_dir.mkdir(exist_ok=True)
        tmp_font = fonts_dir / LABYRINTHE_FONT_FILE
        shutil.copyfile(font_path, tmp_font)

        tmp_ass = tmp_dir / "bilingual.ass"
        bg_hex, fg_hex = _resolve_labyrinthe_colors(labyrinthe_bg)
        write_bilingual_fr_it_ass(
            fr_entries=fr_entries,
            it_entries=it_entries,
            out_path=tmp_ass,
            video_w=video_w,
            video_h=video_h,
            font_path=tmp_font,
            font_size_ref=font_size_ref,
            it_size_ratio=BILINGUAL_IT_SIZE_RATIO,
            bg_hex=bg_hex,
            fg_hex=fg_hex,
        )

        vf_filter = (
            f"scale={video_w}:{video_h},setsar=1,ass=bilingual.ass:fontsdir=fonts"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path.resolve()),
            "-vf",
            vf_filter,
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(out_mp4.resolve()),
        ]
        try:
            _run_ffmpeg(cmd, cwd=str(tmp_dir), cancel_event=cancel_event)
        except CancelledError:
            out_mp4.unlink(missing_ok=True)
            raise


def prepare_subtitles(
    video_path: Path,
    source_label: str,
    target_label: str,
    quality_label: str,
    output_mode: str,
    subtitle_style: str,
    progress_cb: ProgressCallback,
    cancel_event: threading.Event | None = None,
    bilingual_fr_it: bool = False,
    output_dir: Path | None = None,
    whisper_model: WhisperModel | None = None,
    translator_cache: dict[tuple[str, str], object] | None = None,
    bilingual_pair: str | None = None,
    translation_engine: str = ENGINE_ARGOS,
    noise_reduction: str = NOISE_REDUCTION_DEFAULT,
    labyrinthe_bg: str = LABYRINTHE_BG_DEFAULT,
    font_size_label: str = DEFAULT_FONT_SIZE_LABEL,
) -> SubtitleDraft:
    """Étape 1 : transcription Whisper + phrases + traduction(s), puis libération RAM."""
    video_path = video_path.resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Vidéo introuvable : {video_path}")

    active_pair = bilingual_pair or (BILINGUAL_FR_IT if bilingual_fr_it else None)
    if active_pair is not None:
        if active_pair not in BILINGUAL_PAIRS:
            raise ValueError(f"Mode bilingue inconnu : {active_pair}")
        output_mode = "MP4 incrusté"
        subtitle_style = STYLE_LABYRINTHE

    if output_mode in ("MKV activable", "MP4 incrusté") and not find_ffmpeg():
        raise RuntimeError(
            "FFmpeg est introuvable. Placez ffmpeg.exe dans le même dossier que "
            "l'application (ou choisissez le mode « Fichier .srt »)."
        )

    if output_mode == "MP4 incrusté" and subtitle_style == STYLE_LABYRINTHE:
        if find_font(LABYRINTHE_FONT_FILE) is None:
            raise FileNotFoundError(
                f"Police introuvable : fonts/{LABYRINTHE_FONT_FILE}\n"
                f"Placez {LABYRINTHE_FONT_FILE} dans le dossier fonts/ ou sélectionnez "
                "le style « Classique blanc »."
            )

    src_code = None if source_label == "Détection auto" else LANGUAGES[source_label][0]
    tgt_code, _tgt_iso3 = LANGUAGES[target_label]
    model_size = WHISPER_MODELS[quality_label]

    _check_cancel(cancel_event)
    owns_whisper = whisper_model is None
    model: WhisperModel | None = None
    segments = None
    info = None
    words: list[dict] = []
    detected_lang = (src_code or "en").lower().split("-")[0]

    try:
        if owns_whisper:
            progress_cb(0.03, f"Chargement du modèle Whisper ({model_size})…")
            model = load_whisper_model(model_size)
        else:
            model = whisper_model
            progress_cb(0.05, f"Modèle Whisper ({model_size}) prêt…")

        _check_cancel(cancel_event)
        vad_enabled, vad_params = NOISE_REDUCTION_MODES.get(
            noise_reduction, NOISE_REDUCTION_MODES[NOISE_REDUCTION_DEFAULT]
        )
        progress_cb(0.08, f"Transcription audio en cours (VAD : {noise_reduction})…")
        transcribe_kwargs: dict = {
            "language": src_code,
            "word_timestamps": True,
            "vad_filter": vad_enabled,
            "beam_size": 5,
        }
        if vad_enabled and vad_params is not None:
            transcribe_kwargs["vad_parameters"] = vad_params
        if src_code in PUNCTUATION_PROMPTS:
            transcribe_kwargs["initial_prompt"] = PUNCTUATION_PROMPTS[src_code]
        segments, info = model.transcribe(str(video_path), **transcribe_kwargs)

        duration = float(info.duration or 0.0)
        for seg in segments:
            _check_cancel(cancel_event)
            if seg.words:
                for w_idx, w in enumerate(seg.words):
                    words.append(
                        {
                            "word": w.word,
                            "start": float(w.start),
                            "end": float(w.end),
                            "new_segment": (w_idx == 0),
                        }
                    )
            elif seg.text and seg.text.strip():
                words.append(
                    {
                        "word": seg.text.strip(),
                        "start": float(seg.start),
                        "end": float(seg.end),
                        "new_segment": True,
                    }
                )
            if duration > 0:
                ratio = min(1.0, float(seg.end) / duration)
                transcribe_span = 0.42 if active_pair is not None else 0.47
                progress_cb(
                    0.08 + ratio * transcribe_span,
                    f"Transcription : {int(ratio * 100)} % ({len(words)} mots)…",
                )

        detected_lang = (src_code or info.language or "en").lower().split("-")[0]
    finally:
        segments = None
        info = None
        model = None
        if owns_whisper:
            gc.collect()

    if not words:
        raise RuntimeError("Aucune parole détectée dans cette vidéo.")

    _check_cancel(cancel_event)
    owns_cache = translator_cache is None
    active_cache: dict[tuple[str, str], object] = (
        {} if translator_cache is None else translator_cache
    )

    try:
        # Mode bilingue (FR / IT ou EN / IT) : FR/EN éditable + IT conservé tel quel (Option A)
        if active_pair is not None:
            bottom_code, top_code, bottom_tag, top_tag, _out_suffix = BILINGUAL_PAIRS[
                active_pair
            ]
            progress_cb(0.51, "Reconstruction des phrases complètes…")
            sentences = _ensure_terminal_punctuation(
                reconstruct_sentences(words), detected_lang
            )
            source_sentences = [Sentence(s.start, s.end, s.text) for s in sentences]

            bottom_sentences = _translate_sentences(
                sentences=sentences,
                src_code=detected_lang,
                tgt_code=bottom_code,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                p_start=0.52,
                p_end=0.71,
                label_prefix=f"Traduction {bottom_tag} (bas)",
                translator_cache=active_cache,
                translation_engine=translation_engine,
            )
            top_sentences = _translate_sentences(
                sentences=sentences,
                src_code=detected_lang,
                tgt_code=top_code,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                p_start=0.72,
                p_end=0.91,
                label_prefix=f"Traduction {top_tag} (haut)",
                translator_cache=active_cache,
                translation_engine=translation_engine,
            )

            _check_cancel(cancel_event)
            progress_cb(
                1.0,
                f"Brouillon prêt ({bottom_tag} / {top_tag}) : {len(sentences)} phrases.",
            )
            return SubtitleDraft(
                video_path=video_path,
                source_lang=detected_lang,
                target_lang=f"{bottom_code}+{top_code}",
                target_label=target_label,
                output_mode=output_mode,
                subtitle_style=subtitle_style,
                bilingual_pair=active_pair,
                labyrinthe_bg=labyrinthe_bg,
                font_size_label=font_size_label,
                output_dir=output_dir,
                source_sentences=source_sentences,
                primary_sentences=bottom_sentences,
                secondary_sentences=top_sentences,
            )

        # Mode Normal
        progress_cb(0.56, "Reconstruction des phrases complètes…")
        sentences = _ensure_terminal_punctuation(
            reconstruct_sentences(words), detected_lang
        )
        source_sentences = [Sentence(s.start, s.end, s.text) for s in sentences]

        translated_sentences = _translate_sentences(
            sentences=sentences,
            src_code=detected_lang,
            tgt_code=tgt_code,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            p_start=0.60,
            p_end=0.90,
            label_prefix="Traduction phrase par phrase",
            translator_cache=active_cache,
            translation_engine=translation_engine,
        )

        _check_cancel(cancel_event)
        progress_cb(1.0, f"Brouillon prêt : {len(sentences)} phrases.")
        return SubtitleDraft(
            video_path=video_path,
            source_lang=detected_lang,
            target_lang=tgt_code,
            target_label=target_label,
            output_mode=output_mode,
            subtitle_style=subtitle_style,
            bilingual_pair=None,
            labyrinthe_bg=labyrinthe_bg,
            font_size_label=font_size_label,
            output_dir=output_dir,
            source_sentences=source_sentences,
            primary_sentences=translated_sentences,
            secondary_sentences=None,
        )
    finally:
        if owns_cache:
            active_cache.clear()
            gc.collect()


def render_subtitles(
    draft: SubtitleDraft,
    progress_cb: ProgressCallback,
    cancel_event: threading.Event | None = None,
) -> ProcessResult:
    """Étape 2 : découpe les phrases validées et génère le fichier final (.srt / MKV / MP4)."""
    video_path = draft.video_path.resolve()
    if not video_path.is_file():
        raise FileNotFoundError(f"Vidéo introuvable : {video_path}")

    active_pair = draft.bilingual_pair
    output_mode = draft.output_mode
    subtitle_style = draft.subtitle_style
    if active_pair is not None:
        if active_pair not in BILINGUAL_PAIRS:
            raise ValueError(f"Mode bilingue inconnu : {active_pair}")
        output_mode = "MP4 incrusté"
        subtitle_style = STYLE_LABYRINTHE

    ffmpeg: str | None = None
    if output_mode in ("MKV activable", "MP4 incrusté"):
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError(
                "FFmpeg est introuvable. Placez ffmpeg.exe dans le même dossier que "
                "l'application (ou choisissez le mode « Fichier .srt »)."
            )

    if output_mode == "MP4 incrusté" and subtitle_style == STYLE_LABYRINTHE:
        if find_font(LABYRINTHE_FONT_FILE) is None:
            raise FileNotFoundError(
                f"Police introuvable : fonts/{LABYRINTHE_FONT_FILE}\n"
                f"Placez {LABYRINTHE_FONT_FILE} dans le dossier fonts/ ou sélectionnez "
                "le style « Classique blanc »."
            )

    primary_active = [
        Sentence(s.start, s.end, s.text.strip())
        for s in draft.primary_sentences
        if s.text.strip()
    ]
    if not primary_active:
        raise ValueError(
            "Toutes les phrases sont vides. Conservez ou saisissez au moins "
            "une réplique avant de générer le fichier."
        )

    font_size_ref = _resolve_font_size_ref(draft.font_size_label)
    burn_max_chars, burn_max_line = _wrap_limits_for_font_size(font_size_ref)
    output_dir = draft.output_dir

    _check_cancel(cancel_event)

    # Mode bilingue (FR / IT ou EN / IT) : incrustation MP4 seule (aucun fichier .srt créé)
    if active_pair is not None and ffmpeg:
        bottom_code, top_code, bottom_tag, top_tag, out_suffix = BILINGUAL_PAIRS[
            active_pair
        ]
        secondary_active = [
            Sentence(s.start, s.end, s.text.strip())
            for s in (draft.secondary_sentences or [])
            if s.text.strip()
        ]
        progress_cb(
            0.10, f"Découpage lisible des sous-titres {bottom_tag} et {top_tag}…"
        )
        bottom_entries = build_srt_entries(
            primary_active, max_cue_chars=burn_max_chars, max_line=burn_max_line
        )
        top_max_chars, top_max_line = _wrap_limits_for_font_size(
            max(14, int(round(font_size_ref * BILINGUAL_IT_SIZE_RATIO)))
        )
        top_entries = build_srt_entries(
            secondary_active, max_cue_chars=top_max_chars, max_line=top_max_line
        )

        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
        final_path = _safe_output_path(video_path, out_suffix, output_dir)
        progress_cb(
            0.30,
            f"Incrustation {bottom_tag} (Labyrinthe, bas) + {top_tag} (Classique blanc, haut)…",
        )
        burn_bilingual_fr_it_mp4(
            ffmpeg=ffmpeg,
            video_path=video_path,
            fr_entries=bottom_entries,
            it_entries=top_entries,
            out_mp4=final_path,
            cancel_event=cancel_event,
            labyrinthe_bg=draft.labyrinthe_bg,
            font_size_ref=font_size_ref,
        )

        progress_cb(
            1.0,
            f"Terminé ({bottom_tag} / {top_tag}) ! {len(primary_active)} phrases → {final_path.name}",
        )
        return ProcessResult(
            source_lang=draft.source_lang,
            target_lang=f"{bottom_code}+{top_code}",
            sentence_count=len(primary_active),
            cue_count=len(bottom_entries),
            srt_path=None,
            final_path=final_path,
            bilingual=True,
            bilingual_pair=active_pair,
        )

    # Mode Normal
    tgt_code, tgt_iso3 = LANGUAGES[draft.target_label]
    progress_cb(0.10, "Découpage lisible et écriture du fichier .srt…")
    entries = build_srt_entries(primary_active)

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = _safe_output_path(video_path, f".{tgt_code}.srt", output_dir)
    write_srt(entries, srt_path)
    final_path = srt_path

    if output_mode == "MKV activable" and ffmpeg:
        progress_cb(0.30, "Intégration de la piste sous-titres dans le MKV…")
        final_path = _safe_output_path(video_path, f".{tgt_code}.mkv", output_dir)
        mux_softsub_mkv(
            ffmpeg,
            video_path,
            srt_path,
            final_path,
            tgt_iso3,
            draft.target_label,
            cancel_event=cancel_event,
        )
    elif output_mode == "MP4 incrusté" and ffmpeg:
        progress_cb(
            0.30,
            f"Incrustation des sous-titres ({subtitle_style}) dans le MP4…",
        )
        final_path = _safe_output_path(
            video_path, f".{tgt_code}.sous-titres.mp4", output_dir
        )
        burn_entries = (
            entries
            if (burn_max_chars, burn_max_line) == (84, 42)
            else build_srt_entries(
                primary_active,
                max_cue_chars=burn_max_chars,
                max_line=burn_max_line,
            )
        )
        burn_hardsub_mp4(
            ffmpeg=ffmpeg,
            video_path=video_path,
            srt_path=srt_path,
            entries=burn_entries,
            out_mp4=final_path,
            subtitle_style=subtitle_style,
            cancel_event=cancel_event,
            labyrinthe_bg=draft.labyrinthe_bg,
            font_size_ref=font_size_ref,
        )

    progress_cb(1.0, f"Terminé ! {len(primary_active)} phrases → {final_path.name}")
    return ProcessResult(
        source_lang=draft.source_lang,
        target_lang=tgt_code,
        sentence_count=len(primary_active),
        cue_count=len(entries),
        srt_path=srt_path,
        final_path=final_path,
        bilingual=False,
    )


def process_video(
    video_path: Path,
    source_label: str,
    target_label: str,
    quality_label: str,
    output_mode: str,
    subtitle_style: str,
    progress_cb: ProgressCallback,
    cancel_event: threading.Event | None = None,
    bilingual_fr_it: bool = False,
    output_dir: Path | None = None,
    whisper_model: WhisperModel | None = None,
    translator_cache: dict[tuple[str, str], object] | None = None,
    bilingual_pair: str | None = None,
    translation_engine: str = ENGINE_ARGOS,
    noise_reduction: str = NOISE_REDUCTION_DEFAULT,
    labyrinthe_bg: str = LABYRINTHE_BG_DEFAULT,
    font_size_label: str = DEFAULT_FONT_SIZE_LABEL,
) -> ProcessResult:
    """Pipeline complet : transcription -> phrases -> traduction(s) -> .srt / MKV / MP4."""
    draft = prepare_subtitles(
        video_path=video_path,
        source_label=source_label,
        target_label=target_label,
        quality_label=quality_label,
        output_mode=output_mode,
        subtitle_style=subtitle_style,
        progress_cb=lambda frac, msg: progress_cb(
            min(0.90, max(0.0, frac) * 0.90), msg
        ),
        cancel_event=cancel_event,
        bilingual_fr_it=bilingual_fr_it,
        output_dir=output_dir,
        whisper_model=whisper_model,
        translator_cache=translator_cache,
        bilingual_pair=bilingual_pair,
        translation_engine=translation_engine,
        noise_reduction=noise_reduction,
        labyrinthe_bg=labyrinthe_bg,
        font_size_label=font_size_label,
    )
    return render_subtitles(
        draft=draft,
        progress_cb=lambda frac, msg: progress_cb(
            min(1.0, 0.91 + max(0.0, frac) * 0.09), msg
        ),
        cancel_event=cancel_event,
    )

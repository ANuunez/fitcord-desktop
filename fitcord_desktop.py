#!/usr/bin/env python3
"""FitCord Desktop — Compressor de clips pesados e ficheiros para Discord."""

from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from PIL import Image
    HAS_PILLOW = True
except ImportError:
    HAS_PILLOW = False

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False

APP_TITLE = "FitCord Desktop"
CONFIG_PATH = Path.home() / ".fitcord_desktop.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".wmv", ".flv"}
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus"}

# Paleta escura inspirada no Discord
BG = "#1e1f22"
SURFACE = "#2b2d31"
SURFACE_ALT = "#313338"
BORDER = "#3f4147"
TEXT = "#f2f3f5"
MUTED = "#b5bac1"
ACCENT = "#5865f2"
ACCENT_HOVER = "#4752c4"
SUCCESS = "#23a559"
DANGER = "#da373c"
WARN = "#f0b232"

CHUNK_SIZE = 1024 * 1024  # 1 MB para dividir/juntar ficheiros gigantes com pouca RAM


def format_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = min(int(math.log(num_bytes, 1024)), len(units) - 1)
    value = num_bytes / (1024 ** idx)
    return f"{value:.2f} {units[idx]}" if idx >= 2 else f"{value:.1f} {units[idx]}"


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


def detect_category(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    return "other"


def find_binary(name: str, custom_dir: str = "") -> str | None:
    exe_name = f"{name}.exe" if os.name == "nt" else name
    if custom_dir:
        base = Path(custom_dir)
        for candidate in (base / exe_name, base / "bin" / exe_name):
            if candidate.is_file():
                return str(candidate)
    return shutil.which(name) or shutil.which(exe_name)


def unique_output_path(folder: Path, stem: str, ext: str) -> Path:
    candidate = folder / f"{stem}{ext}"
    counter = 1
    while candidate.exists():
        candidate = folder / f"{stem}_{counter}{ext}"
        counter += 1
    return candidate


def subprocess_hidden_kwargs() -> dict:
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def probe_media(ffprobe_path: str, file_path: Path) -> tuple[float, int, int, bool]:
    """Devolve (duracao_seg, largura, altura, tem_audio)."""
    cmd = [
        ffprobe_path,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        **subprocess_hidden_kwargs(),
    )
    data = json.loads(res.stdout or "{}")
    duration = float(data.get("format", {}).get("duration") or 0.0)
    width = 0
    height = 0
    has_audio = False

    for stream in data.get("streams", []):
        codec_type = stream.get("codec_type")
        if codec_type == "video" and width == 0:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            if duration <= 0 and stream.get("duration"):
                duration = float(stream["duration"])
        elif codec_type == "audio":
            has_audio = True

    return duration, width, height, has_audio


def choose_video_scale(video_kbps: int, src_height: int) -> int | None:
    if video_kbps < 450:
        max_h = 360
    elif video_kbps < 900:
        max_h = 480
    elif video_kbps < 1900:
        max_h = 720
    else:
        max_h = 1080
    return max_h if src_height > max_h else None


def parse_ffmpeg_time_line(line: str) -> float | None:
    if line.startswith("out_time_us="):
        raw = line.split("=", 1)[1].strip()
        if raw.isdigit():
            return int(raw) / 1_000_000.0
    elif line.startswith("out_time="):
        raw = line.split("=", 1)[1].strip()
        match = re.match(r"(\d+):(\d+):(\d+(?:\.\d+)?)", raw)
        if match:
            return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
    return None


def split_file_stream(
    src_path: Path,
    out_dir: Path,
    chunk_limit: int,
    prefix_name: str,
    cancel_event: threading.Event,
    progress_cb,
) -> list[Path]:
    total = src_path.stat().st_size
    written_total = 0
    part_num = 1
    parts: list[Path] = []

    with src_path.open("rb") as src:
        while True:
            if cancel_event.is_set():
                for p in parts:
                    p.unlink(missing_ok=True)
                raise InterruptedError("Operação cancelada.")

            remaining = chunk_limit
            part_path = out_dir / f"{prefix_name}.part{part_num:03d}"
            wrote_any = False

            with part_path.open("wb") as dst:
                while remaining > 0:
                    if cancel_event.is_set():
                        dst.close()
                        part_path.unlink(missing_ok=True)
                        for p in parts:
                            p.unlink(missing_ok=True)
                        raise InterruptedError("Operação cancelada.")

                    data = src.read(min(CHUNK_SIZE, remaining))
                    if not data:
                        break
                    dst.write(data)
                    wrote_any = True
                    remaining -= len(data)
                    written_total += len(data)
                    if total > 0:
                        progress_cb(min(100.0, (written_total / total) * 100.0))

            if not wrote_any:
                part_path.unlink(missing_ok=True)
                break

            parts.append(part_path)
            part_num += 1

    return parts


def parse_part_order(path: Path) -> tuple[int, str]:
    match = re.search(r"\.part(\d+)$", path.name, re.IGNORECASE)
    return (int(match.group(1)) if match else 0, path.name.lower())


def restore_merged_name(first_part_name: str) -> str:
    return re.sub(r"\.part\d+$", "", first_part_name, flags=re.IGNORECASE) or "ficheiro_reconstruido"


def parse_dnd_paths(raw: str) -> list[Path]:
    pattern = re.compile(r"\{([^}]+)\}|(\S+)")
    paths: list[Path] = []
    for match in pattern.finditer(raw.strip()):
        token = match.group(1) or match.group(2)
        p = Path(token)
        if p.is_file():
            paths.append(p)
    return paths


BaseTk = TkinterDnD.Tk if HAS_DND else tk.Tk


class FitCordApp(BaseTk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("840x670")
        self.minsize(720, 560)
        self.configure(bg=BG)

        self.cfg = load_config()
        self.out_dir = self.cfg.get("output_dir", "")
        self.queue_files: list[Path] = []
        self.merge_files: list[Path] = []
        self.cancel_event = threading.Event()
        self.active_proc: subprocess.Popen | None = None
        self.worker_thread: threading.Thread | None = None

        self.target_mb_var = tk.StringVar(value="10")
        self.img_format_var = tk.StringVar(value="WEBP")
        self.out_dir_label_var = tk.StringVar(value=self.out_dir or "Mesma pasta do ficheiro original")
        self.ffmpeg_dir_var = tk.StringVar(value=self.cfg.get("ffmpeg_dir", ""))
        self.status_var = tk.StringVar(value="Pronto. Adiciona um ou mais ficheiros para começar.")
        self.progress_var = tk.DoubleVar(value=0.0)
        self.tool_status_var = tk.StringVar(value="")

        self._configure_styles()
        self._build_ui()
        self._refresh_tool_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 17, "bold"))
        style.configure("Section.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 9, "bold"))

        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=SURFACE,
            foreground=MUTED,
            padding=(16, 8),
            font=("Segoe UI", 10, "bold"),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", ACCENT), ("active", SURFACE_ALT)],
            foreground=[("selected", "#ffffff"), ("active", TEXT)],
        )

        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 8),
            borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", ACCENT_HOVER), ("disabled", BORDER)])

        style.configure(
            "Success.TButton",
            background=SUCCESS,
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 8),
            borderwidth=0,
        )

        style.configure(
            "Danger.TButton",
            background=DANGER,
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 8),
            borderwidth=0,
        )

        style.configure(
            "Ghost.TButton",
            background=SURFACE_ALT,
            foreground=TEXT,
            font=("Segoe UI", 9, "bold"),
            padding=(10, 6),
            borderwidth=0,
        )
        style.map("Ghost.TButton", background=[("active", BORDER)])

        style.configure(
            "Horizontal.TProgressbar",
            background=ACCENT,
            troughcolor=BG,
            borderwidth=0,
            thickness=10,
        )

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=16)
        outer.pack(fill="both", expand=True)

        header = ttk.Frame(outer)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(header, text="FitCord Desktop", style="Title.TLabel").pack(side="left")

        self.tool_badge = tk.Label(
            header,
            textvariable=self.tool_status_var,
            bg=SURFACE,
            fg=MUTED,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        )
        self.tool_badge.pack(side="right")

        ttk.Label(
            outer,
            text="Comprime clips pesados (1 GB+), imagens, áudio ou divide qualquer ficheiro abaixo do limite do Discord.",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 10))

        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)

        self.tab_compress = ttk.Frame(self.notebook, padding=12)
        self.tab_merge = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(self.tab_compress, text="Comprimir / Ajustar")
        self.notebook.add(self.tab_merge, text="Juntar Partes (.part)")

        self._build_compress_tab()
        self._build_merge_tab()

        footer = ttk.Frame(outer, style="Card.TFrame", padding=12)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Label(footer, textvariable=self.status_var, style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Progressbar(
            footer,
            variable=self.progress_var,
            maximum=100,
            style="Horizontal.TProgressbar",
        ).pack(fill="x")

    def _build_compress_tab(self) -> None:
        opts = ttk.Frame(self.tab_compress, style="Card.TFrame", padding=12)
        opts.pack(fill="x", pady=(0, 10))

        top_row = ttk.Frame(opts, style="Card.TFrame")
        top_row.pack(fill="x")

        ttk.Label(top_row, text="LIMITE (MB):", style="Section.TLabel").pack(side="left", padx=(0, 8))
        for label, mb in [("10 MB (Grátis)", "10"), ("25 MB (Email)", "25"), ("50 MB (Nitro Basic)", "50")]:
            ttk.Button(
                top_row,
                text=label,
                style="Ghost.TButton",
                command=lambda v=mb: self.target_mb_var.set(v),
            ).pack(side="left", padx=3)

        ttk.Label(top_row, text="Outro:", style="CardMuted.TLabel").pack(side="left", padx=(10, 4))
        tk.Entry(
            top_row,
            textvariable=self.target_mb_var,
            width=6,
            bg=BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            justify="center",
        ).pack(side="left", ipady=3)

        ttk.Label(top_row, text="Imagem:", style="CardMuted.TLabel").pack(side="left", padx=(16, 4))
        ttk.Combobox(
            top_row,
            textvariable=self.img_format_var,
            values=["WEBP", "JPEG"],
            width=6,
            state="readonly",
        ).pack(side="left")

        path_row = ttk.Frame(opts, style="Card.TFrame")
        path_row.pack(fill="x", pady=(10, 0))

        ttk.Button(path_row, text="Pasta de saída...", style="Ghost.TButton", command=self._choose_output_dir).pack(side="left")
        ttk.Label(path_row, textvariable=self.out_dir_label_var, style="CardMuted.TLabel").pack(side="left", padx=8)
        ttk.Button(path_row, text="Localizar FFmpeg...", style="Ghost.TButton", command=self._choose_ffmpeg_dir).pack(side="right")

        list_card = ttk.Frame(self.tab_compress, style="Card.TFrame", padding=12)
        list_card.pack(fill="both", expand=True)

        hint = (
            "FILA DE FICHEIROS (arrasta para aqui ou clica em Adicionar)"
            if HAS_DND
            else "FILA DE FICHEIROS (clica em Adicionar ficheiros)"
        )
        ttk.Label(list_card, text=hint, style="Section.TLabel").pack(anchor="w", pady=(0, 6))

        list_wrap = ttk.Frame(list_card, style="Card.TFrame")
        list_wrap.pack(fill="both", expand=True)

        self.file_listbox = tk.Listbox(
            list_wrap,
            selectmode="extended",
            bg=BG,
            fg=TEXT,
            selectbackground=ACCENT,
            selectforeground="#ffffff",
            relief="flat",
            borderwidth=0,
            font=("Consolas", 9),
            activestyle="none",
        )
        scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=self.file_listbox.yview)
        self.file_listbox.configure(yscrollcommand=scroll.set)
        self.file_listbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        if HAS_DND:
            self.file_listbox.drop_target_register(DND_FILES)
            self.file_listbox.dnd_bind("<<Drop>>", self._on_drop_compress)

        btn_row = ttk.Frame(list_card, style="Card.TFrame")
        btn_row.pack(fill="x", pady=(10, 0))

        ttk.Button(btn_row, text="+ Adicionar ficheiros", style="Ghost.TButton", command=self._add_files).pack(side="left")
        ttk.Button(btn_row, text="Remover selecionados", style="Ghost.TButton", command=self._remove_selected).pack(side="left", padx=6)
        ttk.Button(btn_row, text="Limpar fila", style="Ghost.TButton", command=self._clear_queue).pack(side="left")

        self.cancel_btn = ttk.Button(btn_row, text="Cancelar", style="Danger.TButton", command=self._cancel_job, state="disabled")
        self.cancel_btn.pack(side="right", padx=(6, 0))
        self.start_btn = ttk.Button(btn_row, text="Comprimir fila", style="Accent.TButton", command=self._start_compression)
        self.start_btn.pack(side="right")

        self.log_box = tk.Text(
            self.tab_compress,
            height=5,
            bg=SURFACE,
            fg=MUTED,
            relief="flat",
            font=("Consolas", 8),
            state="disabled",
            wrap="word",
        )
        self.log_box.pack(fill="x", pady=(10, 0))

    def _build_merge_tab(self) -> None:
        card = ttk.Frame(self.tab_merge, style="Card.TFrame", padding=14)
        card.pack(fill="both", expand=True)

        ttk.Label(
            card,
            text="Seleciona todas as partes (.part001, .part002...) — incluindo partes vindas do FitCord Web — para reconstruir o ficheiro original.",
            style="CardMuted.TLabel",
        ).pack(anchor="w", pady=(0, 8))

        self.merge_listbox = tk.Listbox(
            card,
            bg=BG,
            fg=TEXT,
            selectbackground=ACCENT,
            relief="flat",
            borderwidth=0,
            font=("Consolas", 9),
        )
        self.merge_listbox.pack(fill="both", expand=True)

        if HAS_DND:
            self.merge_listbox.drop_target_register(DND_FILES)
            self.merge_listbox.dnd_bind("<<Drop>>", self._on_drop_merge)

        btn_row = ttk.Frame(card, style="Card.TFrame")
        btn_row.pack(fill="x", pady=(10, 0))

        ttk.Button(btn_row, text="+ Selecionar partes", style="Ghost.TButton", command=self._add_merge_parts).pack(side="left")
        ttk.Button(btn_row, text="Limpar", style="Ghost.TButton", command=self._clear_merge_parts).pack(side="left", padx=6)
        self.merge_btn = ttk.Button(btn_row, text="Juntar e guardar ficheiro", style="Success.TButton", command=self._start_merge)
        self.merge_btn.pack(side="right")

    def _refresh_tool_status(self) -> None:
        ffmpeg = find_binary("ffmpeg", self.ffmpeg_dir_var.get())
        ffprobe = find_binary("ffprobe", self.ffmpeg_dir_var.get())
        if ffmpeg and ffprobe:
            ff_text, fg = "FFmpeg OK", "#4ade80"
        else:
            ff_text, fg = "Sem FFmpeg", WARN
        pil_text = "Pillow OK" if HAS_PILLOW else "Sem Pillow"
        self.tool_status_var.set(f"{ff_text}  |  {pil_text}")
        self.tool_badge.configure(fg=fg)

    def _log(self, text: str) -> None:
        def _append() -> None:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", text + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.after(0, _append)

    def _set_status(self, text: str, progress: float | None = None) -> None:
        def _update() -> None:
            self.status_var.set(text)
            if progress is not None:
                self.progress_var.set(max(0.0, min(100.0, progress)))
        self.after(0, _update)

    def _choose_output_dir(self) -> None:
        folder = filedialog.askdirectory(title="Escolher pasta de saída")
        if folder:
            self.out_dir = folder
            self.out_dir_label_var.set(folder)
            self.cfg["output_dir"] = folder
            save_config(self.cfg)

    def _choose_ffmpeg_dir(self) -> None:
        folder = filedialog.askdirectory(title="Pasta que contém ffmpeg / ffprobe (ou pasta bin)")
        if folder:
            self.ffmpeg_dir_var.set(folder)
            self.cfg["ffmpeg_dir"] = folder
            save_config(self.cfg)
            self._refresh_tool_status()

    def _add_paths_to_queue(self, paths: list[Path]) -> None:
        existing = set(self.queue_files)
        for p in paths:
            if p.is_file() and p not in existing:
                self.queue_files.append(p)
                existing.add(p)
        self._redraw_queue()

    def _redraw_queue(self) -> None:
        self.file_listbox.delete(0, "end")
        labels = {"video": "VIDEO", "image": "IMG  ", "audio": "AUDIO", "other": "OUTRO"}
        for p in self.queue_files:
            cat = labels[detect_category(p)]
            size = format_bytes(p.stat().st_size) if p.exists() else "?"
            self.file_listbox.insert("end", f"[{cat}]  {p.name}  ({size})")

    def _add_files(self) -> None:
        chosen = filedialog.askopenfilenames(title="Adicionar ficheiros")
        if chosen:
            self._add_paths_to_queue([Path(c) for c in chosen])

    def _on_drop_compress(self, event) -> None:
        self._add_paths_to_queue(parse_dnd_paths(event.data))

    def _remove_selected(self) -> None:
        for idx in reversed(list(self.file_listbox.curselection())):
            del self.queue_files[idx]
        self._redraw_queue()

    def _clear_queue(self) -> None:
        self.queue_files.clear()
        self._redraw_queue()

    def _add_merge_parts(self) -> None:
        chosen = filedialog.askopenfilenames(title="Selecionar partes (.part001, .part002...)")
        if chosen:
            self.merge_files = sorted([Path(c) for c in chosen], key=parse_part_order)
            self._redraw_merge()

    def _on_drop_merge(self, event) -> None:
        dropped = parse_dnd_paths(event.data)
        if dropped:
            self.merge_files = sorted(dropped, key=parse_part_order)
            self._redraw_merge()

    def _redraw_merge(self) -> None:
        self.merge_listbox.delete(0, "end")
        for p in self.merge_files:
            size = format_bytes(p.stat().st_size) if p.exists() else "?"
            self.merge_listbox.insert("end", f"{p.name}  ({size})")

    def _clear_merge_parts(self) -> None:
        self.merge_files.clear()
        self._redraw_merge()

    def _set_busy(self, busy: bool) -> None:
        def _apply() -> None:
            self.start_btn.configure(state="disabled" if busy else "normal")
            self.merge_btn.configure(state="disabled" if busy else "normal")
            self.cancel_btn.configure(state="normal" if busy else "disabled")
        self.after(0, _apply)

    def _terminate_active_proc(self) -> None:
        proc = self.active_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _cancel_job(self) -> None:
        self.cancel_event.set()
        self._terminate_active_proc()
        self._set_status("A cancelar operação...", None)

    def _start_compression(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            return
        if not self.queue_files:
            messagebox.showinfo(APP_TITLE, "Adiciona pelo menos um ficheiro à fila.")
            return

        try:
            target_mb = float(self.target_mb_var.get().replace(",", ".").strip())
            if target_mb <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_TITLE, "Indica um limite válido em MB (ex.: 10, 25 ou 50).")
            return

        # Margem de 6% para compensar overhead do contentor e nunca passar o limite
        target_bytes = int(target_mb * 0.94 * 1024 * 1024)
        self.cancel_event.clear()
        self._set_busy(True)

        self.worker_thread = threading.Thread(
            target=self._run_queue,
            args=(list(self.queue_files), target_mb, target_bytes, self.img_format_var.get(), self.out_dir, self.ffmpeg_dir_var.get().strip()),
            daemon=True,
        )
        self.worker_thread.start()

    def _run_queue(
        self,
        files: list[Path],
        target_mb: float,
        target_bytes: int,
        img_fmt: str,
        custom_out: str,
        ffmpeg_dir: str,
    ) -> None:
        ffmpeg = find_binary("ffmpeg", ffmpeg_dir)
        ffprobe = find_binary("ffprobe", ffmpeg_dir)
        ok_count = 0
        fail_count = 0

        try:
            for idx, src in enumerate(files, start=1):
                if self.cancel_event.is_set():
                    self._log("[CANCELADO] Fila interrompida.")
                    break

                out_dir = Path(custom_out) if custom_out else src.parent
                out_dir.mkdir(parents=True, exist_ok=True)
                cat = detect_category(src)
                prefix = f"[{idx}/{len(files)}] {src.name}"

                try:
                    if cat == "video":
                        if not ffmpeg or not ffprobe:
                            raise RuntimeError("FFmpeg/ffprobe não encontrado. Instala o FFmpeg ou usa 'Localizar FFmpeg...'.")
                        if src.stat().st_size <= target_bytes:
                            self._log(f"[OK] {src.name} já cabe abaixo de {target_mb:g} MB ({format_bytes(src.stat().st_size)}).")
                            ok_count += 1
                            continue
                        out_path = self._compress_video(src, out_dir, target_bytes, ffmpeg, ffprobe, prefix)
                        self._log(f"[OK] {src.name} -> {out_path.name} ({format_bytes(out_path.stat().st_size)})")
                        ok_count += 1

                    elif cat == "image":
                        if not HAS_PILLOW:
                            raise RuntimeError("Pillow não instalado. Corre: pip install Pillow")
                        out_path = self._compress_image(src, out_dir, target_bytes, img_fmt, prefix)
                        self._log(f"[OK] {src.name} -> {out_path.name} ({format_bytes(out_path.stat().st_size)})")
                        ok_count += 1

                    elif cat == "audio":
                        if not ffmpeg or not ffprobe:
                            raise RuntimeError("FFmpeg/ffprobe não encontrado para comprimir áudio.")
                        if src.stat().st_size <= target_bytes:
                            self._log(f"[OK] {src.name} já cabe abaixo de {target_mb:g} MB ({format_bytes(src.stat().st_size)}).")
                            ok_count += 1
                            continue
                        outputs = self._compress_audio(src, out_dir, target_bytes, ffmpeg, ffprobe, prefix)
                        desc = outputs[0].name if len(outputs) == 1 else f"{len(outputs)} partes (.part)"
                        self._log(f"[OK] {src.name} -> {desc}")
                        ok_count += 1

                    else:
                        if src.stat().st_size <= target_bytes:
                            self._log(f"[OK] {src.name} já cabe abaixo de {target_mb:g} MB ({format_bytes(src.stat().st_size)}).")
                            ok_count += 1
                            continue
                        outputs = self._compress_or_split_other(src, out_dir, target_bytes, prefix)
                        desc = outputs[0].name if len(outputs) == 1 else f"{len(outputs)} partes (.part)"
                        self._log(f"[OK] {src.name} -> {desc}")
                        ok_count += 1

                except InterruptedError:
                    self._log(f"[CANCELADO] {src.name}")
                    break
                except Exception as exc:
                    fail_count += 1
                    self._log(f"[ERRO] {src.name}: {exc}")

            if self.cancel_event.is_set():
                self._set_status("Operação cancelada.", 0.0)
            else:
                self._set_status(f"Concluído! {ok_count} OK, {fail_count} com erro.", 100.0)
        finally:
            self.active_proc = None
            self._set_busy(False)

    def _run_ffmpeg_with_progress(
        self,
        cmd: list[str],
        duration: float,
        pass_label: str,
        offset_pct: float,
        span_pct: float,
    ) -> None:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **subprocess_hidden_kwargs(),
        )
        self.active_proc = proc
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if self.cancel_event.is_set():
                    self._terminate_active_proc()
                    raise InterruptedError("Operação cancelada.")
                cur_s = parse_ffmpeg_time_line(line)
                if cur_s is not None and duration > 0:
                    ratio = min(1.0, max(0.0, cur_s / duration))
                    self._set_status(f"{pass_label} ({ratio * 100:.0f}%)", offset_pct + ratio * span_pct)

            _, stderr_text = proc.communicate()
            if self.cancel_event.is_set():
                raise InterruptedError("Operação cancelada.")
            if proc.returncode != 0:
                last_lines = "\n".join((stderr_text or "").strip().splitlines()[-3:])
                raise RuntimeError(last_lines or "FFmpeg falhou.")
        finally:
            if proc.poll() is None:
                self._terminate_active_proc()
            self.active_proc = None

    def _compress_video(
        self,
        src: Path,
        out_dir: Path,
        target_bytes: int,
        ffmpeg: str,
        ffprobe: str,
        prefix: str,
    ) -> Path:
        self._set_status(f"{prefix} — a analisar vídeo...", 2.0)
        duration, _, height, has_audio = probe_media(ffprobe, src)
        if duration <= 0:
            raise RuntimeError("Não foi possível obter a duração do vídeo.")

        total_kbps = int((target_bytes * 8) / (duration * 1000))
        if has_audio:
            audio_kbps = 96 if total_kbps >= 600 else (64 if total_kbps >= 250 else 48)
        else:
            audio_kbps = 0

        video_kbps = max(80, total_kbps - audio_kbps)
        max_h = choose_video_scale(video_kbps, height)
        vf_args = ["-vf", f"scale=-2:{max_h}"] if max_h else []
        out_path = unique_output_path(out_dir, f"{src.stem}_fitcord", ".mp4")

        with tempfile.TemporaryDirectory(prefix="fitcord_") as tmp_dir:
            pass_log = str(Path(tmp_dir) / "ffmpeg2pass")

            cmd1 = [
                ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
                *vf_args,
                "-c:v", "libx264", "-preset", "medium",
                "-b:v", f"{video_kbps}k",
                "-pass", "1", "-passlogfile", pass_log,
                "-an", "-f", "null",
                "-progress", "pipe:1", "-nostats",
                os.devnull,
            ]
            self._run_ffmpeg_with_progress(cmd1, duration, f"{prefix} — Passo 1/2 ({video_kbps} kbps)", 0.0, 42.0)

            audio_args = ["-c:a", "aac", "-b:a", f"{audio_kbps}k"] if has_audio else ["-an"]
            cmd2 = [
                ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
                *vf_args,
                "-c:v", "libx264", "-preset", "medium",
                "-pix_fmt", "yuv420p",
                "-b:v", f"{video_kbps}k",
                "-pass", "2", "-passlogfile", pass_log,
                *audio_args,
                "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats",
                str(out_path),
            ]
            try:
                self._run_ffmpeg_with_progress(cmd2, duration, f"{prefix} — Passo 2/2 ({video_kbps} kbps)", 42.0, 58.0)
            except Exception:
                out_path.unlink(missing_ok=True)
                raise

        return out_path

    def _compress_audio(
        self,
        src: Path,
        out_dir: Path,
        target_bytes: int,
        ffmpeg: str,
        ffprobe: str,
        prefix: str,
    ) -> list[Path]:
        self._set_status(f"{prefix} — a analisar áudio...", 5.0)
        duration, _, _, _ = probe_media(ffprobe, src)
        if duration <= 0:
            return self._compress_or_split_other(src, out_dir, target_bytes, prefix)

        kbps = int((target_bytes * 8) / (duration * 1000))
        if kbps < 24:
            return self._compress_or_split_other(src, out_dir, target_bytes, prefix)

        kbps = min(320, max(24, kbps))
        out_path = unique_output_path(out_dir, f"{src.stem}_fitcord", ".mp3")
        channels = "1" if kbps < 64 else "2"
        cmd = [
            ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
            "-vn", "-c:a", "libmp3lame",
            "-b:a", f"{kbps}k", "-ac", channels,
            "-progress", "pipe:1", "-nostats",
            str(out_path),
        ]
        try:
            self._run_ffmpeg_with_progress(cmd, duration, f"{prefix} — MP3 {kbps} kbps", 5.0, 95.0)
        except Exception:
            out_path.unlink(missing_ok=True)
            raise
        return [out_path]

    def _compress_image(self, src: Path, out_dir: Path, target_bytes: int, img_fmt: str, prefix: str) -> Path:
        self._set_status(f"{prefix} — a otimizar imagem...", 15.0)
        ext = ".webp" if img_fmt == "WEBP" else ".jpg"
        save_fmt = "WEBP" if img_fmt == "WEBP" else "JPEG"
        out_path = unique_output_path(out_dir, f"{src.stem}_fitcord", ext)

        with Image.open(src) as im:
            if save_fmt == "JPEG" and im.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[3])
                base_img = bg
            elif save_fmt == "JPEG":
                base_img = im.convert("RGB")
            else:
                base_img = im.copy()

            scales = [1.0, 0.85, 0.72, 0.6, 0.5, 0.4, 0.3, 0.2]
            best_bytes: bytes | None = None
            resized = base_img

            for s_idx, scale in enumerate(scales):
                if self.cancel_event.is_set():
                    raise InterruptedError("Operação cancelada.")

                nw = max(1, int(base_img.width * scale))
                nh = max(1, int(base_img.height * scale))
                resized = base_img if scale == 1.0 else base_img.resize((nw, nh), Image.Resampling.LANCZOS)
                self._set_status(f"{prefix} — a testar {nw}x{nh}...", 20.0 + (s_idx / len(scales)) * 75.0)

                low, high = 15, 95
                candidate: bytes | None = None
                for _ in range(7):
                    mid = (low + high) // 2
                    buf = io.BytesIO()
                    if save_fmt == "WEBP":
                        resized.save(buf, format="WEBP", quality=mid, method=4)
                    else:
                        resized.save(buf, format="JPEG", quality=mid, optimize=True)
                    raw = buf.getvalue()
                    if len(raw) <= target_bytes:
                        candidate = raw
                        low = mid + 1
                    else:
                        high = mid - 1

                if candidate is not None:
                    best_bytes = candidate
                    break

            if best_bytes is None:
                buf = io.BytesIO()
                resized.save(buf, format=save_fmt, quality=15)
                best_bytes = buf.getvalue()

        out_path.write_bytes(best_bytes)
        self._set_status(f"{prefix} — imagem concluída!", 100.0)
        return out_path

    def _compress_or_split_other(self, src: Path, out_dir: Path, target_bytes: int, prefix: str) -> list[Path]:
        self._set_status(f"{prefix} — a comprimir em ZIP...", 15.0)
        zip_path = unique_output_path(out_dir, src.stem, ".zip")
        try:
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
                zf.write(src, arcname=src.name)

            if self.cancel_event.is_set():
                zip_path.unlink(missing_ok=True)
                raise InterruptedError("Operação cancelada.")

            if zip_path.stat().st_size <= target_bytes:
                self._set_status(f"{prefix} — ZIP pronto!", 100.0)
                return [zip_path]

            if zip_path.stat().st_size < src.stat().st_size:
                self._set_status(f"{prefix} — ZIP ainda acima do limite; a dividir...", 40.0)
                parts = split_file_stream(
                    zip_path, out_dir, target_bytes, zip_path.name, self.cancel_event,
                    lambda pct: self._set_status(f"{prefix} — a dividir ({pct:.0f}%)", 40.0 + pct * 0.6),
                )
                zip_path.unlink(missing_ok=True)
                return parts

            zip_path.unlink(missing_ok=True)
            self._set_status(f"{prefix} — a dividir original em partes...", 40.0)
            return split_file_stream(
                src, out_dir, target_bytes, src.name, self.cancel_event,
                lambda pct: self._set_status(f"{prefix} — a dividir ({pct:.0f}%)", 40.0 + pct * 0.6),
            )
        except Exception:
            zip_path.unlink(missing_ok=True)
            raise

    def _start_merge(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            return
        if len(self.merge_files) < 2:
            messagebox.showinfo(APP_TITLE, "Seleciona pelo menos 2 partes (.part001, .part002...).")
            return

        restored_name = restore_merged_name(self.merge_files[0].name)
        save_path_str = filedialog.asksaveasfilename(
            title="Guardar ficheiro reconstruído",
            initialfile=restored_name,
        )
        if not save_path_str:
            return

        save_path = Path(save_path_str)
        parts_copy = list(self.merge_files)
        self.cancel_event.clear()
        self._set_busy(True)

        def _worker() -> None:
            total = sum(p.stat().st_size for p in parts_copy if p.exists())
            copied = 0
            try:
                with save_path.open("wb") as out:
                    for p in parts_copy:
                        with p.open("rb") as inp:
                            while True:
                                if self.cancel_event.is_set():
                                    raise InterruptedError("Operação cancelada.")
                                chunk = inp.read(CHUNK_SIZE)
                                if not chunk:
                                    break
                                out.write(chunk)
                                copied += len(chunk)
                                if total > 0:
                                    pct = (copied / total) * 100.0
                                    self._set_status(f"A juntar {p.name}... ({pct:.0f}%)", pct)
                self._set_status(
                    f"Ficheiro reconstruído: {save_path.name} ({format_bytes(save_path.stat().st_size)})",
                    100.0,
                )
            except InterruptedError:
                save_path.unlink(missing_ok=True)
                self._set_status("Junção cancelada.", 0.0)
            except Exception as exc:
                save_path.unlink(missing_ok=True)
                self._set_status(f"Erro ao juntar partes: {exc}", 0.0)
            finally:
                self._set_busy(False)

        self.worker_thread = threading.Thread(target=_worker, daemon=True)
        self.worker_thread.start()

    def _on_close(self) -> None:
        self._cancel_job()
        self.destroy()


if __name__ == "__main__":
    app = FitCordApp()
    app.mainloop()

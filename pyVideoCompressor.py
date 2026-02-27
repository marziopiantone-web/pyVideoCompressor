import os
import csv
import shutil
import subprocess
import threading
import time
import queue
import tkinter as tk
from tkinter import filedialog, messagebox
from tkinter import ttk

# =========================
# Utility UI
# =========================
def choose_source_folder():
    folder = filedialog.askdirectory()
    if folder:
        entry_source.delete(0, tk.END)
        entry_source.insert(0, folder)

def choose_source_file():
    file_path = filedialog.askopenfilename(
        title="Seleziona un file",
        filetypes=[
            ("Tutti i file", "*.*"),
            ("Video comuni", "*.mp4;*.mkv;*.avi;*.mov;*.m4v;*.wmv;*.flv;*.webm;*.mts;*.m2ts;*.ts")
        ]
    )
    if file_path:
        entry_source_file.delete(0, tk.END)
        entry_source_file.insert(0, file_path)

def choose_dest_folder():
    folder = filedialog.askdirectory()
    if folder:
        entry_dest.delete(0, tk.END)
        entry_dest.insert(0, folder)

def update_mode_ui(*args):
    mode = mode_var.get()
    if mode == "folder":
        entry_source.config(state="normal")
        btn_browse_src.config(state="normal")
        entry_source_file.config(state="disabled")
        btn_browse_file.config(state="disabled")
    else:
        entry_source.config(state="disabled")
        btn_browse_src.config(state="disabled")
        entry_source_file.config(state="normal")
        btn_browse_file.config(state="normal")

# =========================
# Helper: rilevazione video
# =========================
def is_ffprobe_available():
    try:
        subprocess.run(["ffprobe", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except Exception:
        return False

FFPROBE_OK = is_ffprobe_available()

def is_video_file_readable(path):
    """
    Ritorna True se ffprobe individua almeno uno stream video.
    Se ffprobe non è disponibile, come fallback prova a considerarlo video (best effort).
    """
    if not os.path.isfile(path):
        return False
    if not FFPROBE_OK:
        # Fallback: assumiamo video e lasciamo a ffmpeg l'eventuale errore
        return True
    try:
        # Seleziona il primo stream video; se esiste, esce con rc=0 e output non vuoto
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", path
        ]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out = (r.stdout or "").strip().lower()
        return (r.returncode == 0) and ("video" in out)
    except Exception:
        return False

# =========================
# Core
# =========================
def compress_videos():
    mode = mode_var.get()
    source_folder = entry_source.get().strip()
    source_file = entry_source_file.get().strip()
    dest = entry_dest.get().strip()
    prefix = entry_prefix.get().strip()
    suffix = entry_suffix.get().strip()
    crf = entry_crf.get().strip()
    copy_others = copy_others_var.get()
    overwrite = overwrite_var.get()

    # Validazioni base
    if not dest:
        messagebox.showerror("Errore", "Seleziona la cartella di destinazione")
        return

    if mode == "folder":
        if not source_folder:
            messagebox.showerror("Errore", "Seleziona la cartella sorgente")
            return
    else:
        if not source_file:
            messagebox.showerror("Errore", "Seleziona un file sorgente")
            return

    # Evita ricorsione: destinazione dentro la sorgente (solo per modalità cartella)
    if mode == "folder":
        try:
            src_abs = os.path.abspath(source_folder)
            dst_abs = os.path.abspath(dest)
            if os.path.commonpath([src_abs]) == os.path.commonpath([src_abs, dst_abs]):
                messagebox.showerror(
                    "Errore",
                    "La cartella destinazione non può essere interna alla cartella sorgente.\n"
                    "Scegli una destinazione esterna."
                )
                return
        except Exception:
            pass

    if not crf.isdigit():
        messagebox.showerror("Errore", "CRF deve essere un numero (es: 28)")
        return

    try:
        max_workers = int(spin_workers.get())
        if max_workers < 1:
            max_workers = 1
    except Exception:
        max_workers = 2

    os.makedirs(dest, exist_ok=True)

    # Stato UI
    btn_start.config(state="disabled")
    btn_cancel.config(state="normal")
    btn_browse_src.config(state="disabled")
    btn_browse_file.config(state="disabled")
    btn_browse_dst.config(state="disabled")
    status_var.set("Preparazione...")
    progress_var.set(0)
    progress_label_var.set("0 / 0")

    # Flag di cancellazione e strutture condivise
    cancel_event = threading.Event()

    # Registra i processi ffmpeg attivi per poterli terminare in caso di annullamento
    live_procs = set()
    live_procs_lock = threading.Lock()

    # Log CSV
    log_path = os.path.join(dest, "compression_log.csv")
    log_lock = threading.Lock()

    # Counters
    counters = {
        "processed": 0,
        "compressed_ok": 0,           # creati da zero
        "compressed_overwritten": 0,  # sovrascritti
        "compressed_skipped": 0,
        "copied_ok": 0,               # creati da zero
        "copied_overwritten": 0,      # sovrascritti
        "copied_skipped": 0,
        "errors": 0,
        "total": 0
    }
    counters_lock = threading.Lock()

    def ui_update_progress():
        progress_label_var.set(f"{counters['processed']} / {counters['total']}")
        progress_var.set(counters["processed"])

    # Callback del bottone Annulla
    def on_cancel():
        if not cancel_event.is_set():
            cancel_event.set()
            status_var.set("Annullamento in corso...")
            # Termina eventuali processi FFmpeg in esecuzione
            with live_procs_lock:
                for p in list(live_procs):
                    try:
                        p.terminate()  # cross-platform
                    except Exception:
                        pass

    btn_cancel.configure(command=on_cancel)

    def write_log_row(row, write_header_if_needed=True):
        header = [
            "file_name", "type", "src", "dst", "status",
            "returncode", "size_before", "size_after",
            "start_time", "end_time", "duration_sec", "note"
        ]
        with log_lock:
            need_header = write_header_if_needed and not os.path.exists(log_path)
            with open(log_path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f, delimiter=";")
                if need_header:
                    w.writerow(header)
                w.writerow(row)

    # 1) Scansione e build dei task
    def build_tasks():
        tasks = []  # dict: {'type':'compress'|'copy','src':..., 'dst':...}

        def dst_for_video(src_path):
            base_no_ext = os.path.splitext(os.path.basename(src_path))[0]
            out_name = f"{prefix}{base_no_ext}{suffix}.mp4"
            return os.path.join(dest, out_name)

        if mode == "file":
            src_path = os.path.abspath(source_file)
            if is_video_file_readable(src_path):
                dst_path = dst_for_video(src_path)
                tasks.append({"type": "compress", "src": src_path, "dst": dst_path})
            else:
                if copy_others:
                    dst_path = os.path.join(dest, os.path.basename(src_path))
                    tasks.append({"type": "copy", "src": src_path, "dst": dst_path})
            return tasks

        # Modalità cartella: ricrea il tree
        for root_dir, _, files in os.walk(source_folder):
            if not files:
                continue
            rel_dir = os.path.relpath(root_dir, source_folder)
            target_dir = os.path.join(dest, rel_dir) if rel_dir != "." else dest

            for fname in files:
                src_path = os.path.join(root_dir, fname)
                if is_video_file_readable(src_path):
                    base_no_ext = os.path.splitext(fname)[0]
                    out_name = f"{prefix}{base_no_ext}{suffix}.mp4"
                    dst_path = os.path.join(target_dir, out_name)
                    tasks.append({"type": "compress", "src": src_path, "dst": dst_path})
                else:
                    if copy_others:
                        dst_path = os.path.join(target_dir, fname)
                        tasks.append({"type": "copy", "src": src_path, "dst": dst_path})

        return tasks

    # 2) Worker multi-thread
    def task_worker(q: queue.Queue):
        while not cancel_event.is_set():
            try:
                t = q.get_nowait()
            except queue.Empty:
                break

            short_name = os.path.basename(t["src"])
            root.after(0, lambda s=short_name: status_var.set(f"Elaborazione: {s}"))

            os.makedirs(os.path.dirname(t["dst"]), exist_ok=True)

            start_t = time.time()
            start_time_str = time.strftime("%Y-%m-%d %H:%M:%S")
            size_before = None
            size_after = None
            status = "error"
            returncode = ""
            note = ""

            try:
                if t["type"] == "compress":
                    existed_before = os.path.exists(t["dst"])
                    if existed_before and not overwrite:
                        status = "skipped"
                        note = "esistente, overwrite=OFF"
                        with counters_lock:
                            counters["compressed_skipped"] += 1
                    else:
                        try:
                            size_before = os.path.getsize(t["src"])
                        except Exception:
                            size_before = None

                        cmd = [
                            "ffmpeg",
                            "-y",  # forza overwrite a livello ffmpeg (controllo logico fatto sopra)
                            "-i", t["src"],
                            "-vf", "scale=1280:-2",
                            "-c:v", "libx265",
                            "-crf", entry_crf.get().strip(),
                            "-c:a", "copy",
                            t["dst"]
                        ]
                        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        with live_procs_lock:
                            live_procs.add(p)

                        while True:
                            if cancel_event.is_set():
                                try:
                                    p.terminate()
                                except Exception:
                                    pass
                                p.wait()
                                returncode = "terminated"
                                status = "error"
                                note = "cancellato"
                                break

                            ret = p.poll()
                            if ret is not None:
                                returncode = ret
                                break
                            time.sleep(0.2)

                        with live_procs_lock:
                            live_procs.discard(p)

                        if not cancel_event.is_set():
                            if isinstance(returncode, int) and returncode == 0 and os.path.exists(t["dst"]):
                                status = "ok"
                                if existed_before and overwrite:
                                    note = "overwrite"
                                    with counters_lock:
                                        counters["compressed_overwritten"] += 1
                                else:
                                    with counters_lock:
                                        counters["compressed_ok"] += 1
                            else:
                                status = "error"
                                with counters_lock:
                                    counters["errors"] += 1

                        try:
                            if os.path.exists(t["dst"]):
                                size_after = os.path.getsize(t["dst"])
                        except Exception:
                            size_after = None

                elif t["type"] == "copy":
                    existed_before = os.path.exists(t["dst"])
                    if existed_before and not overwrite:
                        status = "skipped"
                        note = "esistente, overwrite=OFF"
                        with counters_lock:
                            counters["copied_skipped"] += 1
                    else:
                        if cancel_event.is_set():
                            status = "error"
                            note = "cancellato"
                        else:
                            try:
                                size_before = os.path.getsize(t["src"])
                            except Exception:
                                size_before = None
                            shutil.copy2(t["src"], t["dst"])  # sovrascrive se esiste
                            status = "ok"
                            if existed_before and overwrite:
                                note = "overwrite"
                                with counters_lock:
                                    counters["copied_overwritten"] += 1
                            else:
                                with counters_lock:
                                    counters["copied_ok"] += 1
                            try:
                                size_after = os.path.getsize(t["dst"])
                            except Exception:
                                size_after = None

            except Exception as e:
                status = "error"
                note = f"eccezione: {e}"
                with counters_lock:
                    counters["errors"] += 1
            finally:
                end_t = time.time()
                end_time_str = time.strftime("%Y-%m-%d %H:%M:%S")
                duration = end_t - start_t

                # Log riga
                write_log_row([
                    os.path.basename(t["src"]),  # file_name
                    t["type"],                   # type
                    t["src"],                    # src
                    t["dst"],                    # dst
                    status,                      # status
                    returncode,                  # returncode
                    size_before,                 # size_before
                    size_after,                  # size_after
                    start_time_str,              # start_time
                    end_time_str,                # end_time
                    f"{duration:.2f}",           # duration_sec
                    note                         # note
                ])

                # Avanzamento
                with counters_lock:
                    counters["processed"] += 1
                root.after(0, ui_update_progress)
                q.task_done()

    def controller():
        tasks = build_tasks()
        total = len(tasks)

        if total == 0:
            def ui_no_files():
                btn_start.config(state="normal")
                btn_cancel.config(state="disabled")
                btn_browse_src.config(state="normal")
                btn_browse_file.config(state="normal")
                btn_browse_dst.config(state="normal")
                status_var.set("Nessun file da processare.")
                if mode == "file":
                    messagebox.showinfo("Nessun file", "Il file selezionato non è video (o non leggibile da FFmpeg) e la copia 'altri file' è disattivata.")
                else:
                    messagebox.showinfo("Nessun file", "Nessun elemento da elaborare (controlla cartelle e opzioni).")
            root.after(0, ui_no_files)
            return

        with counters_lock:
            counters["total"] = total

        def ui_prepare():
            progress_bar["maximum"] = total
            progress_var.set(0)
            progress_label_var.set(f"0 / {total}")
            status_var.set(f"Avvio {max_workers} worker...")
        root.after(0, ui_prepare)

        # Coda e avvio worker
        q = queue.Queue()
        for t in tasks:
            q.put(t)

        workers = []
        for _ in range(max_workers):
            th = threading.Thread(target=task_worker, args=(q,), daemon=True)
            th.start()
            workers.append(th)

        # Attendi completamento
        for th in workers:
            th.join()

        # UI finale
        def ui_done():
            btn_start.config(state="normal")
            btn_cancel.config(state="disabled")
            btn_browse_src.config(state="normal")
            btn_browse_file.config(state="normal")
            btn_browse_dst.config(state="normal")

            if cancel_event.is_set():
                status_var.set("Operazione annullata.")
                title = "Annullato"
            else:
                status_var.set("Completato.")
                title = "Completato"

            msg = (
                f"Compressioni create: {counters['compressed_ok']}\n"
                f"Compressioni sovrascritte:{counters['compressed_overwritten']}\n"
                f"Compressioni skippate: {counters['compressed_skipped']}\n"
                f"Copie create (altri file): {counters['copied_ok']}\n"
                f"Copie sovrascritte: {counters['copied_overwritten']}\n"
                f"Copie skippate: {counters['copied_skipped']}\n"
                f"Errori: {counters['errors']}\n\n"
                f"Log CSV: {log_path}"
            )
            messagebox.showinfo(title, msg)
        root.after(0, ui_done)

    threading.Thread(target=controller, daemon=True).start()

# =========================
# GUI TKINTER
# =========================
root = tk.Tk()
root.title("Video Compressor H.265 – v1.2 (All-FFmpeg Inputs)")
root.geometry("680x540")
root.resizable(False, False)

# Variabili UI
progress_var = tk.IntVar(value=0)
progress_label_var = tk.StringVar(value="0 / 0")
status_var = tk.StringVar(value="Pronto")
copy_others_var = tk.BooleanVar(value=True)
overwrite_var = tk.BooleanVar(value=False)
mode_var = tk.StringVar(value="folder")  # "folder" | "file"
mode_var.trace_add("write", update_mode_ui)

# --- Sorgente: modalità ---
frm_mode = tk.LabelFrame(root, text="Sorgente")
frm_mode.grid(row=0, column=0, columnspan=3, padx=10, pady=8, sticky="we")

tk.Radiobutton(frm_mode, text="Cartella", variable=mode_var, value="folder").grid(row=0, column=0, padx=8, pady=5, sticky="w")
tk.Radiobutton(frm_mode, text="File singolo", variable=mode_var, value="file").grid(row=0, column=1, padx=8, pady=5, sticky="w")

# Sorgente - Cartella
tk.Label(frm_mode, text="Cartella sorgente:").grid(row=1, column=0, padx=10, pady=8, sticky="e")
entry_source = tk.Entry(frm_mode, width=60)
entry_source.grid(row=1, column=1, sticky="w")
btn_browse_src = tk.Button(frm_mode, text="Sfoglia cartella", command=choose_source_folder)
btn_browse_src.grid(row=1, column=2, padx=5)

# Sorgente - File singolo
tk.Label(frm_mode, text="File sorgente:").grid(row=2, column=0, padx=10, pady=8, sticky="e")
entry_source_file = tk.Entry(frm_mode, width=60, state="disabled")
entry_source_file.grid(row=2, column=1, sticky="w")
btn_browse_file = tk.Button(frm_mode, text="Sfoglia file", state="disabled", command=choose_source_file)
btn_browse_file.grid(row=2, column=2, padx=5)

# Destinazione
tk.Label(root, text="Cartella destinazione:").grid(row=1, column=0, padx=10, pady=8, sticky="e")
entry_dest = tk.Entry(root, width=60)
entry_dest.grid(row=1, column=1, sticky="w")
btn_browse_dst = tk.Button(root, text="Sfoglia", command=choose_dest_folder)
btn_browse_dst.grid(row=1, column=2, padx=5)

# Prefisso / Suffisso / CRF
tk.Label(root, text="Prefisso (opzionale):").grid(row=2, column=0, padx=10, pady=8, sticky="e")
entry_prefix = tk.Entry(root, width=20)
entry_prefix.grid(row=2, column=1, sticky="w")

tk.Label(root, text="Suffisso (opzionale):").grid(row=3, column=0, padx=10, pady=8, sticky="e")
entry_suffix = tk.Entry(root, width=20)
entry_suffix.grid(row=3, column=1, sticky="w")

tk.Label(root, text="Valore CRF (0-51):").grid(row=4, column=0, padx=10, pady=8, sticky="e")
entry_crf = tk.Entry(root, width=10)
entry_crf.insert(0, "28")
entry_crf.grid(row=4, column=1, sticky="w")

# Opzioni
chk_copy = tk.Checkbutton(root, text="Copia i file non-video (o non leggibili da FFmpeg) mantenendo la struttura/destinazione", variable=copy_others_var)
chk_copy.grid(row=5, column=1, columnspan=2, sticky="w", padx=2, pady=5)

chk_overwrite = tk.Checkbutton(root, text="Sovrascrivi se il file di destinazione esiste", variable=overwrite_var)
chk_overwrite.grid(row=6, column=1, columnspan=2, sticky="w", padx=2, pady=5)

# Parallelismo
tk.Label(root, text="Processi paralleli:").grid(row=7, column=0, padx=10, pady=8, sticky="e")
default_workers = min(4, (os.cpu_count() or 2))
spin_workers = tk.Spinbox(root, from_=1, to=max(16, default_workers), width=5)
spin_workers.delete(0, "end")
spin_workers.insert(0, str(default_workers))
spin_workers.grid(row=7, column=1, sticky="w")

# Pulsanti
btn_start = tk.Button(root, text="Avvia Elaborazione", command=compress_videos, bg="lightgreen")
btn_start.grid(row=8, column=1, pady=10, sticky="w")

btn_cancel = tk.Button(root, text="Annulla", state="disabled", bg="#f4cccc")
btn_cancel.grid(row=8, column=2, padx=5, sticky="w")

# Barra di progresso + etichetta conteggio
progress_bar = ttk.Progressbar(root, orient="horizontal", mode="determinate", variable=progress_var, length=500)
progress_bar.grid(row=9, column=1, columnspan=2, padx=10, pady=(10, 2), sticky="w")
tk.Label(root, textvariable=progress_label_var).grid(row=9, column=0, padx=10, sticky="e")

# Stato
tk.Label(root, text="Stato:").grid(row=10, column=0, padx=10, pady=8, sticky="e")
lbl_status = tk.Label(root, textvariable=status_var, anchor="w")
lbl_status.grid(row=10, column=1, columnspan=2, sticky="w")

root.mainloop()
"""Vice City — the Paradise Coin. Desktop wallet + mining + node control.

Design: sidebar navigation, neon-vice cards, sliders for every numeric
parameter. Run:            python -m app.vicecity.app
Headless test:             python -m app.vicecity.app --selftest
"""
import json
import queue
import tkinter as tk
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

if getattr(sys, "frozen", False):          # PyInstaller
    ASSETS = Path(getattr(sys, "_MEIPASS")) / "vicecity_assets"
    if sys.platform == "win32":
        # Tcl probes the ancestors of ordinary paths. An extracted runtime can
        # be readable even when its enclosing profile cannot be enumerated.
        bundle = ASSETS.parent.as_posix()
        if not bundle.startswith("//?/"):
            bundle = "//?/UNC/" + bundle[2:] if bundle.startswith("//") else "//?/" + bundle
        os.environ["TCL_LIBRARY"] = bundle + "/_tcl_data"
        os.environ["TK_LIBRARY"] = bundle + "/_tk_data"
else:
    ASSETS = Path(__file__).resolve().parent / "assets"
sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling modules

import customtkinter as ctk

from coast_ui import CoastIntro, Panorama, blend, glyph

PINK = "#ec4899"
PINK_DARK = "#be185d"
CYAN = "#38bdf8"
GOLD = "#eab308"
BG = "#0f1218"
PANEL = "#171c26"
PANEL2 = "#1f2530"
BORDER = "#2a3342"
DIM = "#94a3b8"
TEXT = "#e2e8f0"
GREEN = "#4ade80"
RED = "#f87171"

APPDATA_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "ViceCity"


# --- headless selftest -------------------------------------------------------
def selftest() -> int:
    import wallet_core
    import mining_core
    print("=== Vice City wallet selftest ===")
    rc = wallet_core.selftest()
    print("gpus           :", mining_core.list_gpus())
    print("cpu cores      :", mining_core.cpu_count())
    return rc


# --- small reusable widgets ----------------------------------------------------
def card(parent, **kw):
    return ctk.CTkFrame(parent, fg_color=kw.get("fg_color", PANEL),
                        corner_radius=16,
                        border_width=1, border_color=BORDER)


def slider_row(parent, label, frm, to, init, fmt=str, width=210,
               progress=None, button=None):
    """Label — slider — live value. Returns (frame, StringVar, slider)."""
    row = ctk.CTkFrame(parent, fg_color="transparent")
    var = ctk.StringVar(value=fmt(init))

    def on_change(v):
        var.set(fmt(float(v)))

    ctk.CTkLabel(row, text=label, text_color=DIM, anchor="w",
                 width=150).pack(side="left")
    slider = ctk.CTkSlider(row, from_=frm, to=to, width=width,
                           number_of_steps=max(1, int(to - frm)),
                           fg_color=BORDER, progress_color=progress or PINK,
                           button_color=button or CYAN,
                           button_hover_color=PINK, command=on_change)
    slider.set(init)
    slider.pack(side="left", padx=10)
    val = ctk.CTkLabel(row, textvariable=var, text_color=CYAN, width=90,
                       font=("Consolas", 12))
    val.pack(side="left")
    return row, var, slider


def status_pill(parent):
    return ctk.CTkLabel(parent, text="●  Проверяем ноду", text_color=DIM,
                        font=("Consolas", 13, "bold"),
                        fg_color=PANEL2, corner_radius=12, width=160,
                        height=30)


# --- GUI ---------------------------------------------------------------------
def run_gui() -> None:
    import theme as theme_mod
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")
    first_page = "Кошелёк"
    while True:
        settings = theme_mod.load_settings()
        colors = theme_mod.effective_theme(settings)
        global PINK, PINK_DARK, CYAN, GOLD, BG, PANEL, PANEL2, BORDER, DIM, GREEN, RED
        PINK, CYAN, GOLD = (colors[key] for key in ("accent", "accent2", "gold"))
        BG, PANEL, PANEL2 = (colors[key] for key in ("bg", "panel", "panel2"))
        BORDER, DIM, GREEN, RED = (colors[k] for k in ("border", "dim", "green", "red"))
        PINK_DARK = blend(PINK, "#341441", .24)
        root = ctk.CTk(fg_color=BG)
        root.title("OCTET HQ · Vice City")
        try:
            root.iconbitmap(str(ASSETS / "icon.ico"))
        except tk.TclError:
            pass
        scale = root._get_window_scaling()
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        width = min(1240, int(screen_w/scale)-32)
        height = min(820, int(screen_h/scale)-68)
        root.geometry(f"{width}x{height}+{int((screen_w-width*scale)/2)}"
                      f"+{max(0, int((screen_h-height*scale)/2)-16)}")
        root.minsize(min(800, width), min(520, height))
        intro = CoastIntro(root, ASSETS / "coast_flight.webp",
                           first_page == "Кошелёк" and settings.get("launch_flight", True))
        result = queue.Queue()
        restarting = False

        def restart_app():
            nonlocal restarting
            restarting = True
            # A new Tk interpreter will run on this same thread. Tcl keeps its
            # pending timers on the thread even after their widgets are gone.
            for timer in root.tk.call("after", "info"):
                root.tk.call("after", "cancel", timer)
            root.destroy()
            # CustomTkinter starts its two shared polling loops on the first
            # widget of the next window once the previous loops have stopped.
            ctk.ScalingTracker.update_loop_running = False
            ctk.AppearanceModeTracker.update_loop_running = False
            if root in ctk.AppearanceModeTracker.app_list:
                ctk.AppearanceModeTracker.app_list.remove(root)

        def load():
            try:
                import wallet_core
                import mining_core
                wallet = wallet_core.load_or_create_wallet()
                gpus = mining_core.list_gpus()
            except Exception as error:
                result.put(error)
            else:
                result.put((wallet, gpus))

        def prepare():
            try:
                state = result.get_nowait()
            except queue.Empty:
                root.after(25, prepare)
                return
            if isinstance(state, Exception):
                from tkinter import messagebox
                messagebox.showerror("OCTET HQ", f"Не удалось открыть кошелёк ({type(state).__name__}).",
                                     parent=root)
                root.destroy()
                return
            pages = build_dashboard(root, settings, colors, *state, restart_app, first_page)

            def build_next():
                try:
                    next(pages)
                except StopIteration as complete:
                    intro.ready = complete.value
                    if intro.skipped:
                        intro.skip()
                    return
                except (OSError, ValueError, tk.TclError) as error:
                    from tkinter import messagebox
                    messagebox.showerror("OCTET HQ", f"Ошибка интерфейса ({type(error).__name__}).",
                                         parent=root)
                    root.destroy()
                    return
                root.tk.call("raise", str(intro))
                root.after(1, build_next)
            build_next()

        threading.Thread(target=load, daemon=True).start()
        root.after(10, prepare)
        root.mainloop()
        if not restarting:
            return
        first_page = "Оформление"


def build_dashboard(root, settings, T, wallet, gpus, restart_app, first_page):
    import hashlib
    from PIL import Image, ImageOps
    import art as _art
    import theme as theme_mod
    import wallet_core
    import mining_core
    import gpu_miner as gm
    import pool as pool_mod

    holder = {"w": wallet}

    def wallet_commit():
        return hashlib.blake2b(holder["w"]["vk"], digest_size=32).hexdigest()

    body = ctk.CTkFrame(root, fg_color=BG, corner_radius=0)
    body.pack(fill="both", expand=True)
    sidebar = ctk.CTkFrame(body, fg_color=PANEL, width=214, corner_radius=0)
    sidebar.pack(side="left", fill="y")
    sidebar.pack_propagate(False)
    ctk.CTkFrame(body, fg_color=BORDER, width=1, corner_radius=0).pack(side="left", fill="y")
    brand = ctk.CTkFrame(sidebar, fg_color="transparent")
    brand.pack(fill="x", padx=20, pady=(30, 35))
    ctk.CTkLabel(brand, image=glyph("brand", PINK, 38), text="").pack(side="left", padx=(0, 10))
    ctk.CTkLabel(brand, text="OCTET HQ", text_color=TEXT,
                 font=("Segoe UI Black", 23)).pack(side="left")

    profile = ctk.CTkFrame(sidebar, fg_color=PANEL2, corner_radius=12)
    profile.pack(side="bottom", fill="x", padx=12, pady=(10, 16))
    ctk.CTkLabel(profile, text="VC", width=33, height=33, corner_radius=10,
                 fg_color=blend(PINK, PANEL, .77), text_color=PINK,
                 font=("Segoe UI Semibold", 14)).pack(side="left", padx=(12, 9), pady=13)
    wallet_name_lbl = ctk.CTkLabel(profile, text=settings.get("wallet_name", "My Vice Wallet"),
                                   text_color=TEXT, anchor="w", justify="left", wraplength=112,
                                   font=("Segoe UI Semibold", 13))
    wallet_name_lbl.pack(side="left", fill="x", expand=True, padx=(0, 5))
    work = ctk.CTkFrame(body, fg_color=BG, corner_radius=0)
    work.pack(side="left", expand=True, fill="both", padx=(16, 12), pady=(16, 8))
    top = ctk.CTkFrame(work, fg_color="transparent")
    top.pack(fill="x", padx=(12, 16), pady=(0, 10))
    heading = ctk.CTkLabel(top, text="", text_color=TEXT, font=("Segoe UI", 30, "bold"))
    heading.pack(side="left")
    network_badge = status_pill(top)
    network_badge.pack(side="right")
    pages_host = ctk.CTkFrame(work, fg_color=BG, corner_radius=0)
    pages_host.pack(fill="both", expand=True)

    nav_buttons = {}
    page_frames = {}
    current = None
    transition = None

    def show(name):
        nonlocal current, transition
        if current == name:
            return
        if transition:
            root.after_cancel(transition)
            transition = None
        previous = current
        if previous:
            page_frames[previous].place_forget()
        current = name
        heading.configure(text=name)
        for n, button in nav_buttons.items():
            on = n == name
            button.configure(fg_color=blend(PINK, PANEL, .80) if on else "transparent",
                             border_width=int(on), border_color=blend(PINK, PANEL, .53),
                             text_color=TEXT if on else DIM)
        frame = page_frames[name]
        started = time.monotonic()
        def move():
            nonlocal transition
            fraction = min(1, (time.monotonic()-started)/.16) if previous else 1
            frame.place(x=0, y=round(10*(1-fraction)**2), relwidth=1, relheight=1)
            transition = root.after(16, move) if fraction < 1 else None
        move()

    def add_nav(label, icon, bottom=False):
        if icon == "appearance":
            ctk.CTkFrame(sidebar, height=1, fg_color=BORDER).pack(fill="x", padx=22, pady=15)
        button = ctk.CTkButton(sidebar, text=label, image=glyph(icon, CYAN if bottom else PINK),
                               compound="left", anchor="w", height=44, border_spacing=12,
                               corner_radius=10, font=("Segoe UI Semibold", 14),
                               fg_color="transparent", text_color=DIM, hover_color=PANEL2,
                               command=lambda: show(label))
        button.pack(fill="x", padx=12, pady=3)
        nav_buttons[label] = button
        page = ctk.CTkScrollableFrame(pages_host, fg_color=BG, corner_radius=0,
                                      scrollbar_button_color=BORDER,
                                      scrollbar_button_hover_color=DIM)
        page_frames[label] = page
        return page

    page_wallet = add_nav("Кошелёк", "wallet")
    page_mining = add_nav("Майнинг", "mining")
    page_node = add_nav("Нода", "node")
    page_pool = add_nav("Пул", "pool")
    page_theme = add_nav("Оформление", "appearance", True)
    page_about = add_nav("О монете", "about", True)
    node_url = ctk.StringVar(value="http://127.0.0.1:9332")
    yield

    wf = page_wallet
    cover_path = theme_mod.active_cover_path(settings)
    cover = None
    if cover_path:
        try:
            with Image.open(cover_path) as custom:
                cover = ImageOps.exif_transpose(custom).convert("RGB")
        except (OSError, ValueError):
            pass
    if cover is None:
        with Image.open(ASSETS / "ocean_drive.jpg") as plate:
            cover = _art.graded_cover(plate, settings.get("cover_palette", T["cover"].split(":")[-1]))
    hero = Panorama(wf, cover, BG, BG)
    hero.configure(height=round(190*work._get_widget_scaling()))
    hero.pack(fill="x", padx=8, pady=(0, 6))

    overview = ctk.CTkFrame(wf, fg_color="transparent")
    overview.pack(fill="x", padx=8, pady=6)
    bal_card = card(overview, fg_color=blend(PINK, PANEL, .94))
    addr_card = card(overview)
    overview.grid_columnconfigure(1, weight=1)
    def arrange_summary(event):
        if event.widget != overview:
            return
        narrow = event.width < 730 * work._get_widget_scaling()
        bal_card.grid(row=0, column=0, columnspan=2 if narrow else 1,
                      sticky="nsew", padx=(0, 0 if narrow else 10))
        addr_card.grid(row=int(narrow), column=0 if narrow else 1, columnspan=2 if narrow else 1,
                       sticky="nsew", pady=(8 if narrow else 0, 0))
    overview.bind("<Configure>", arrange_summary)
    bal_card.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
    addr_card.grid(row=0, column=1, sticky="nsew")
    ctk.CTkLabel(bal_card, text="Доступный баланс", text_color=DIM,
                 font=("Segoe UI Semibold", 14)).pack(anchor="w", padx=18, pady=(12, 0))
    bal_var = ctk.StringVar(value="— VC")
    ctk.CTkLabel(bal_card, textvariable=bal_var, text_color=TEXT,
                 font=("Segoe UI", 32, "bold")).pack(anchor="w", padx=18)
    bal_sub = ctk.CTkLabel(bal_card, text="Ожидание ноды", text_color=DIM,
                           font=("Segoe UI", 12), wraplength=180, anchor="w", justify="left")
    bal_sub.pack(anchor="w", padx=18, pady=(0, 4))
    ctk.CTkButton(bal_card, text="Обновить баланс", command=lambda: refresh_balance(),
                  height=30, fg_color=PANEL2, hover_color=BORDER, text_color=CYAN,
                  border_width=1, border_color=BORDER).pack(anchor="w", padx=18, pady=(0, 14))

    addr_var = ctk.StringVar(value=holder["w"]["address"])
    commit_hex = wallet_commit()
    commit_var = ctk.StringVar(value=commit_hex)
    qr_path = APPDATA_DIR / "address_qr.png"
    def qr_image():
        _art.make_qr(qr_path, addr_var.get())
        with Image.open(qr_path) as img:
            return ctk.CTkImage(img.copy(), size=(108, 108))
    qr_label = ctk.CTkLabel(addr_card, image=qr_image(), text="")
    qr_label.pack(side="right", padx=(0, 16))
    details = ctk.CTkFrame(addr_card, fg_color="transparent")
    details.pack(fill="both", expand=True, side="left", padx=16, pady=(8, 6))
    copy_icon = glyph("copy", CYAN, 16)
    def copy_value(var, message):
        root.clipboard_clear()
        root.clipboard_append(var.get())
        copy_info.configure(text=message, text_color=GREEN)
    for label, var, message in (("Адрес кошелька", addr_var, "Адрес скопирован"),
                                ("Код для входящих платежей (commit)", commit_var, "Код скопирован")):
        ctk.CTkLabel(details, text=label, text_color=TEXT, font=("Segoe UI Semibold", 13),
                     height=24).pack(anchor="w")
        row = ctk.CTkFrame(details, fg_color="transparent")
        row.pack(fill="x", pady=(0, 3))
        ctk.CTkButton(row, text="", image=copy_icon, width=32, height=30,
                      fg_color=PANEL2, hover_color=BORDER,
                      command=lambda v=var, m=message: copy_value(v, m)).pack(side="right", padx=(6, 0))
        ctk.CTkEntry(row, textvariable=var, state="readonly", font=("Consolas", 12),
                     height=30, border_color=BORDER, fg_color=PANEL2).pack(fill="x", expand=True)
    copy_info = ctk.CTkLabel(details, text="ML-DSA-65  ·  FIPS 204", text_color=DIM,
                             height=20, font=("Consolas", 10))
    copy_info.pack(anchor="w")

    def ensure_node() -> bool:
        """Auto-start vicd if unreachable. Returns True when ready."""
        try:
            gm.http_json(node_url.get() + "/api/info", timeout=3)
            return True
        except Exception:
            pass
        # try starting it
        if getattr(sys, "frozen", False):
            exe = Path(sys.executable).resolve().parent / "vicd.exe"
        else:
            exe = Path(__file__).resolve().parents[2] / "node" / "target" / "release" / "vicd.exe"
        if not exe.exists():
            priv_info.configure(text="✗ vicd.exe не найден рядом с кошельком",
                                text_color=RED)
            return False
        node_state["p"] = subprocess.Popen(
            [str(exe), "--datadir", str(APPDATA_DIR / "node"),
             "--rpc-port", "9332", "--p2p-port", "9333"],
            creationflags=subprocess.CREATE_NO_WINDOW)
        for _ in range(20):
            time.sleep(0.5)
            try:
                gm.http_json(node_url.get() + "/api/info", timeout=3)
                return True
            except Exception:
                continue
        return False

    def refresh_balance():
        commit, url = wallet_commit(), node_url.get()
        balance_result = queue.Queue()
        def fetch():
            try:
                info = gm.http_json(url + "/api/info", timeout=4)
                bal = gm.http_json(url + "/api/balance?commit=" + commit, timeout=4)
                balance_result.put((bal["balance"], info["height"]))
            except Exception:
                balance_result.put(None)
        def apply():
            try:
                result = balance_result.get_nowait()
            except queue.Empty:
                root.after(80, apply)
                return
            if commit != wallet_commit() or url != node_url.get():
                return
            if result is None:
                bal_var.set("— VC")
                bal_sub.configure(text="Нода недоступна", text_color=DIM)
            else:
                balance, height = result
                bal_var.set(f"{balance:,} VC".replace(",", " "))
                bal_sub.configure(text=f"Блок {height}", text_color=GREEN)
                set_priv_limit(balance)
                limit = max(1, int(balance))
                selected = min(int(send_slider.get()), int(balance))
                send_slider.configure(to=limit, number_of_steps=limit)
                send_slider.set(selected)
                send_amount_var.set(str(selected))
        threading.Thread(target=fetch, daemon=True).start()
        apply()

    def refresh_wallet_ui():
        nonlocal commit_hex
        commit_hex = wallet_commit()
        commit_var.set(commit_hex)
        addr_var.set(holder["w"]["address"])
        qr_label.configure(image=qr_image())
        bal_var.set("— VC")
        copy_info.configure(text="Кошелёк обновлён", text_color=GREEN)

    def save_cold(cold):
        import tkinter.messagebox as mb
        if wallet_core.WALLET_FILE.exists():
            if not mb.askyesno(
                "Перезаписать кошелёк?",
                "Текущий кошелёк будет ПЕРЕЗАПИСАН. Старые ключи будут "
                "потеряны, если у тебя нет их резервной копии. Продолжить?",
            ):
                return False
        wallet_core.save_cold_wallet(cold, store_seed=True)
        holder["w"] = wallet_core.load_or_create_wallet()
        refresh_wallet_ui()
        root.after(300, refresh_balance)
        return True

    def create_cold_dialog():
        import tkinter.messagebox as mb
        import random as _rnd
        cold = {"data": wallet_core.create_cold_wallet()}
        dlg = ctk.CTkToplevel(root)
        dlg.title("Создание холодного кошелька")
        dlg.geometry("880x700")
        dlg.attributes("-topmost", True)
        ctk.CTkLabel(dlg, text="Запиши 24 слова БУМАГОЙ и спрячь",
                     font=("Segoe UI", 22, "bold"), text_color=PINK).pack(
            pady=(18, 2))
        ctk.CTkLabel(dlg, text="Это единственная копия ключей. Слова нельзя "
                               "восстановить из файла кошелька. Никому их "
                               "не показывай.",
                     text_color=RED, font=("Consolas", 12)).pack(pady=2)
        dlg_scroll = ctk.CTkScrollableFrame(dlg, fg_color=BG, height=420)
        dlg_scroll.pack(fill="both", expand=True, padx=12, pady=8)
        grid = ctk.CTkFrame(dlg_scroll, fg_color=PANEL, corner_radius=14)
        grid.pack(padx=12, pady=8, fill="x")

        def render_words():
            for w in grid.winfo_children():
                w.destroy()
            words = cold["data"]["words"]
            for col in range(4):
                colf = ctk.CTkFrame(grid, fg_color="transparent")
                colf.pack(side="left", fill="both", expand=True, padx=8)
                for i, word in enumerate(words[col * 6:(col + 1) * 6]):
                    n = col * 6 + i + 1
                    ctk.CTkLabel(colf, text=f"{n:2d}. {word}",
                                 font=("Segoe UI", 15, "bold"),
                                 text_color=CYAN).pack(anchor="w", pady=3)

        render_words()
        pass_row = ctk.CTkFrame(dlg, fg_color="transparent")
        pass_row.pack(fill="x", padx=24, pady=6)
        ctk.CTkLabel(pass_row, text="Пассфраза (25-е слово, опционально):",
                     text_color=DIM).pack(side="left")
        pass_var = ctk.StringVar()
        ctk.CTkEntry(pass_row, textvariable=pass_var, show="•",
                     width=260).pack(side="left", padx=8)
        wrote = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(dlg, text="Я записал(а) слова на бумагу",
                        variable=wrote, checkbox_width=22,
                        checkbox_height=22, fg_color=PINK).pack(pady=6)

        verify_row = ctk.CTkFrame(dlg_scroll, fg_color=PANEL2,
                                  corner_radius=12)
        verify_row.pack(fill="x", padx=12, pady=6)
        picks = sorted(_rnd.sample(range(24), 3))
        checks = []
        ctk.CTkLabel(verify_row, text="Проверка — введи слова №",
                     text_color=DIM).pack(side="left", padx=10)
        for n in picks:
            e = ctk.CTkEntry(verify_row, width=150,
                             placeholder_text="#" + str(n + 1))
            e.pack(side="left", padx=6)
            checks.append((n, e))

        def do_create():
            if not wrote.get():
                mb.showwarning("Сначала запиши",
                               "Отметь «Я записал(а)», когда запишешь слова.")
                return
            for n, e in checks:
                if e.get().strip().lower() != cold["data"]["words"][n]:
                    mb.showerror("Проверка не пройдена",
                                 "Слово №" + str(n + 1) + " введено неверно.")
                    return
            cold["data"]["entropy"] = wallet_core.mnemonic_to_entropy(
                cold["data"]["words"], pass_var.get())
            cold["data"]["vk"], cold["data"]["sk"] =                 wallet_core.keygen_from_entropy(cold["data"]["entropy"])
            if save_cold(cold["data"]):
                dlg.destroy()

        brow = ctk.CTkFrame(dlg, fg_color="transparent")
        brow.pack(pady=8)

        def regenerate():
            cold["data"] = wallet_core.create_cold_wallet(pass_var.get())
            render_words()

        ctk.CTkButton(brow, text="⟳ Другие слова", width=150,
                      command=regenerate, fg_color=PANEL2, border_width=1,
                      border_color=BORDER).pack(side="left", padx=6)
        ctk.CTkButton(brow, text="🆕 СОЗДАТЬ КОШЕЛЁК", command=do_create,
                      fg_color=PINK, hover_color=PINK_DARK, text_color="#140B22",
                      font=("Segoe UI", 14, "bold"), height=40,
                      width=220).pack(side="left", padx=6)

    def restore_dialog():
        import tkinter.messagebox as mb
        dlg = ctk.CTkToplevel(root)
        dlg.title("Восстановление из сид-фразы")
        dlg.geometry("760x460")
        dlg.attributes("-topmost", True)
        ctk.CTkLabel(dlg, text="Введи 24 слова (через пробел или с новых "
                               "строк)", font=("Segoe UI", 20, "bold"),
                     text_color=CYAN).pack(pady=(18, 6))
        words_box = ctk.CTkTextbox(dlg, height=140, font=("Consolas", 14),
                                   fg_color=PANEL2, border_width=1,
                                   border_color=BORDER)
        words_box.pack(fill="x", padx=24, pady=6)
        pass_row = ctk.CTkFrame(dlg, fg_color="transparent")
        pass_row.pack(fill="x", padx=24, pady=4)
        ctk.CTkLabel(pass_row, text="Пассфраза (если была):",
                     text_color=DIM).pack(side="left")
        pass_var = ctk.StringVar()
        ctk.CTkEntry(pass_row, textvariable=pass_var, show="•",
                     width=260).pack(side="left", padx=8)

        def do_restore():
            words = words_box.get("0.0", "end").split()
            try:
                w = wallet_core.restore_from_mnemonic(words, pass_var.get())
            except ValueError as e:
                mb.showerror("Ошибка", str(e))
                return
            if save_cold(w):
                dlg.destroy()

        ctk.CTkButton(dlg, text="🔑 ВОССТАНОВИТЬ", command=do_restore,
                      fg_color=PINK, hover_color=PINK_DARK, text_color="#140B22",
                      font=("Segoe UI", 14, "bold"), height=40,
                      width=220).pack(pady=10)

    cold_card = card(wf)
    cold_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(cold_card, text="Холодный кошелёк", text_color=TEXT,
                 font=("Segoe UI Semibold", 17)).pack(anchor="w", padx=20, pady=(12, 0))
    ctk.CTkLabel(cold_card, text="Фраза из 24 слов BIP-39 позволяет восстановить адрес и ключи.",
                 text_color=DIM, font=("Segoe UI", 13), justify="left", wraplength=540).pack(
        anchor="w", padx=20, pady=(0, 6))
    cold_row = ctk.CTkFrame(cold_card, fg_color="transparent")
    cold_row.pack(anchor="w", padx=14, pady=(4, 14))
    ctk.CTkButton(cold_row, text="Создать кошелёк",
                  command=create_cold_dialog, fg_color=PINK, text_color="#140B22",
                  hover_color=PINK_DARK, height=40).pack(side="left", padx=8)
    ctk.CTkButton(cold_row, text="Восстановить из слов",
                  command=restore_dialog, fg_color=PANEL2,
                  hover_color=PANEL, height=40, border_width=1,
                  border_color=BORDER).pack(side="left", padx=8)

    # ------------------------ send ---------------------------------------------
    from dilithium_py.ml_dsa import ML_DSA_65 as _py_dsa
    send_card = card(wf)
    send_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(send_card, text="Перевод VC",
                 text_color=TEXT, font=("Segoe UI Semibold", 17)).pack(
        anchor="w", padx=20, pady=(12, 0))
    ctk.CTkLabel(send_card, text="Код получателя (commit)",
                 text_color=DIM).pack(anchor="w", padx=20, pady=(4, 0))
    to_commit = ctk.StringVar()
    ctk.CTkEntry(send_card, textvariable=to_commit, width=660,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)
    send_row, send_amount_var, send_slider = slider_row(
        send_card, "Сумма VC:", 0, 1, 0, width=240)  # to=1 until balance known
    send_row.pack(fill="x", padx=20, pady=6)

    ctk.CTkLabel(send_card, text="Прозрачный перевод · Подпись ML-DSA-65 на этом устройстве",
                 text_color=DIM, font=("Segoe UI", 12)).pack(
        anchor="w", padx=20, pady=(0, 8))

    def do_send():
        try:
            dst = to_commit.get().strip()
            if len(dst) != 64:
                send_info.configure(text="✗ commit получателя = 64 hex-символа")
                return
            all_utxos = gm.http_json(node_url.get() + "/api/utxos?commit="
                                     + commit_hex, timeout=5)["utxos"]
            if not all_utxos:
                send_info.configure(text="✗ нет средств (нода офлайн?)")
                return
            amount = int(float(send_amount_var.get()))
            # largest-first until covered, capped at 50 inputs (block size)
            utxos = sorted(all_utxos, key=lambda u: -u["amount"])[:50]
            total = sum(u["amount"] for u in utxos)
            if total < amount:
                send_info.configure(text=f"✗ крупные UTXO не покрывают "
                                         f"{amount} (всего {total})")
                return
            amount = int(float(send_amount_var.get()))
            if amount <= 0 or amount > total:
                send_info.configure(text=f"✗ сумма вне диапазона 0…{total}")
                return
            inputs = [{"prev_txid": u["prev_txid"],
                       "out_index": u["out_index"]} for u in utxos]
            outputs = [{"commit": dst, "amount": amount}]
            if total - amount > 0:
                outputs.append({"commit": commit_hex,
                                "amount": total - amount})
            built = gm.http_json(node_url.get() + "/api/tx_unsigned",
                                 {"inputs": inputs, "outputs": outputs},
                                 timeout=10)
            tx = json.loads(built["tx"])
            txid_bytes = bytes.fromhex(built["txid"])
            sk_bytes = bytes.fromhex(holder["w"]["sk_hex"])
            sig = _py_dsa.sign(sk_bytes, txid_bytes)
            for inp in tx["inputs"]:
                # serde Vec<u8> wants byte ARRAYS, not hex strings
                inp["vk"] = list(bytes.fromhex(holder["w"]["vk_hex"]))
                inp["sig"] = list(sig)
            res = gm.http_json(node_url.get() + "/api/tx", tx, timeout=15)
            if "accepted" in res:
                send_info.configure(text=f"✓ отправлено {amount} VC · "
                                         f"tx {res['accepted'][:12]}…")
                root.after(300, refresh_balance)
            else:
                send_info.configure(text=f"✗ отклонено: {res.get('error')}")
        except Exception as e:
            send_info.configure(text=f"✗ {e.__class__.__name__}: {e}")

    ctk.CTkButton(send_card, text="Отправить VC", command=do_send,
                  fg_color=PINK, hover_color=PINK_DARK, text_color="#140B22",
                  font=("Segoe UI", 14, "bold"), height=42, width=200).pack(
        anchor="w", padx=20, pady=(2, 4))
    send_info = ctk.CTkLabel(send_card, text="", height=18, text_color=TEXT,
                             font=("Segoe UI", 12), wraplength=480, justify="left")
    send_info.pack(anchor="w", padx=20, pady=(0, 6))

    # ------------------------ private mode (Tier 2) ----------------------------
    import secrets as _secrets
    priv_card = card(wf)
    priv_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(priv_card, text="🔒 ПРИВАТНЫЙ РЕЖИМ (Tier 2 · ноты)",
                 text_color=CYAN, font=("Consolas", 12, "bold")).pack(
        anchor="w", padx=20, pady=(12, 0))
    notes_lbl = ctk.CTkLabel(priv_card, text="ноты: …", text_color=GOLD,
                             font=("Consolas", 13, "bold"))
    notes_lbl.pack(anchor="w", padx=20, pady=2)

    def refresh_notes():
        # reconcile: a note whose nullifier is burned on-chain is spent
        try:
            for n in wallet_core.unspent_notes():
                nf = hashlib.blake2b(
                    b"vice-nullifier" + bytes.fromhex(n["rho_hex"]) +
                    bytes.fromhex(n["commit_hex"]), digest_size=32).hexdigest()
                r = gm.http_json(node_url.get() + f"/api/nullifier_spent?nf={nf}",
                                 timeout=3)
                if r["spent"]:
                    wallet_core.mark_note_spent(n["commit_hex"])
        except Exception:
            pass
        notes = wallet_core.unspent_notes()
        total = sum(n["amount"] for n in notes)
        notes_lbl.configure(text=f"нот: {len(notes)} · "
                                 f"приватный баланс: {total} VC")

    def _new_note_commit(amount):
        rho = _secrets.token_bytes(32)
        r = _secrets.token_bytes(32)
        vk = bytes.fromhex(holder["w"]["vk_hex"])
        commit = hashlib.blake2b(b"vice-note" + vk + amount.to_bytes(8, "little")
                                 + rho + r, digest_size=32).hexdigest()
        return commit, rho.hex(), r.hex()

    def shield():
        btn_shield.configure(state="disabled", text="⏳ …")
        btn_unshield.configure(state="disabled")
        priv_info.configure(text="проверяю ноду…", text_color=CYAN)
        try:
            if not ensure_node():
                priv_info.configure(text="✗ нода не запустилась — запусти на "
                                         "вкладке 🌐 Нода", text_color=RED)
                return
            _update_priv_max()
            _shield_inner()
        finally:
            btn_shield.configure(state="normal", text="🔒 Экранировать")
            btn_unshield.configure(state="normal")

    def _shield_inner():
        amount = int(float(priv_amount_var.get()))
        if amount <= 0:
            priv_info.configure(text="✗ задай сумму слайдером", text_color=RED)
            return
        try:
            all_utxos = gm.http_json(node_url.get() + "/api/utxos?commit="
                                     + commit_hex, timeout=5)["utxos"]
            utxos = sorted(all_utxos, key=lambda u: -u["amount"])[:50]
            total = sum(u["amount"] for u in utxos)
            if total < amount:
                priv_info.configure(
                    text=f"✗ прозрачных средств {total} < {amount}",
                    text_color=RED)
                return
            commit, rho_hex, r_hex = _new_note_commit(amount)
            inputs = [{"prev_txid": u["prev_txid"],
                       "out_index": u["out_index"]} for u in utxos]
            outputs = [{"commit": commit_hex, "amount": amount,
                        "note_commit": commit}]
            if total - amount > 0:
                outputs.append({"commit": commit_hex,
                                "amount": total - amount})
            built = gm.http_json(node_url.get() + "/api/tx_unsigned",
                                 {"inputs": inputs, "outputs": outputs},
                                 timeout=10)
            tx = json.loads(built["tx"])
            txid_bytes = bytes.fromhex(built["txid"])
            sk_bytes = bytes.fromhex(holder["w"]["sk_hex"])
            sig = _py_dsa.sign(sk_bytes, txid_bytes)
            for inp in tx["inputs"]:
                inp["vk"] = list(bytes.fromhex(holder["w"]["vk_hex"]))
                inp["sig"] = list(sig)
            res = gm.http_json(node_url.get() + "/api/tx", tx, timeout=15)
            if "accepted" in res:
                wallet_core.add_note(commit, holder["w"]["vk_hex"], amount,
                                     rho_hex, r_hex)
                refresh_notes()
                root.after(300, refresh_balance)
                priv_info.configure(
                    text=f"🔒 {amount} VC → нота в mempool, жди блок (~1 мин)"
                         " — баланс уйдёт из прозрачных", text_color=GREEN)
            else:
                priv_info.configure(text=f"✗ отклонено: {res.get('error')}",
                                    text_color=RED)
        except Exception as e:
            priv_info.configure(text=f"✗ {e.__class__.__name__}: {e}",
                                text_color=RED)

    def unshield():
        if not ensure_node():
            priv_info.configure(text="✗ нода не запустилась — запусти на "
                                     "вкладке 🌐 Нода", text_color=RED)
            return
        _unshield_inner()

    def _unshield_inner():
        notes = wallet_core.unspent_notes()
        if not notes:
            priv_info.configure(text="✗ нет нот для раскрытия",
                                text_color=RED)
            return
        n = None
        pinfo = None
        for cand in notes:
            try:
                pinfo = gm.http_json(node_url.get() + "/api/note_path?commit="
                                     + cand["commit_hex"], timeout=5)
                n = cand
                break
            except Exception:
                continue
        if n is None:
            priv_info.configure(text="✗ нет смайненных нот (экранируй и "
                                     "дождись блока)", text_color=RED)
            return
        try:
            built = gm.http_json(node_url.get() + "/api/tx_unsigned", {
                "inputs": [{
                    "prev_txid": hashlib.blake2b(
                        b"vice-nullifier" +
                        bytes.fromhex(n["rho_hex"]) +
                        bytes.fromhex(n["commit_hex"]),
                        digest_size=32).hexdigest(),
                    "out_index": 0,
                    "note_spend": {
                        "vk": n["vk_hex"], "amount": n["amount"],
                        "rho": n["rho_hex"], "r": n["r_hex"],
                        "index": pinfo["index"], "path": pinfo["path"],
                    },
                }],
                "outputs": [{"commit": commit_hex, "amount": n["amount"]}],
            }, timeout=10)
            tx = json.loads(built["tx"])
            txid_bytes = bytes.fromhex(built["txid"])
            sk_bytes = bytes.fromhex(holder["w"]["sk_hex"])
            sig = _py_dsa.sign(sk_bytes, txid_bytes)
            tx["inputs"][0]["vk"] = list(bytes.fromhex(n["vk_hex"]))
            tx["inputs"][0]["sig"] = list(sig)
            res = gm.http_json(node_url.get() + "/api/tx", tx, timeout=15)
            if "accepted" in res:
                wallet_core.mark_note_spent(n["commit_hex"])  # горит в блоке
                refresh_notes()
                root.after(300, refresh_balance)
                priv_info.configure(
                    text=f"🔓 {n['amount']} VC раскрыто — транзакция в "
                         f"mempool, жди блок (~1 мин)", text_color=GREEN)
            else:
                priv_info.configure(text=f"✗ отклонено: {res.get('error')}",
                                    text_color=RED)
        except Exception as e:
            priv_info.configure(text=f"✗ {e.__class__.__name__}: {e}",
                                text_color=RED)

    priv_amount_row, priv_amount_var, priv_slider = slider_row(
        priv_card, "Сумма, VC:", 0, 1, 0, width=220)
    priv_amount_row.pack(fill="x", padx=20, pady=4)

    def _update_priv_max():
        try:
            bal = gm.http_json(node_url.get() + "/api/balance?commit="
                               + commit_hex, timeout=3)["balance"]
            set_priv_limit(bal)
        except Exception:
            pass

    def set_priv_limit(bal):
        priv_slider.configure(to=max(1, bal), number_of_steps=max(1, bal))
        priv_slider.set(min(bal, 10_000_000))
        priv_amount_var.set(str(min(bal, 10_000_000)))

    priv_row = ctk.CTkFrame(priv_card, fg_color="transparent")
    priv_row.pack(pady=(4, 6))
    priv_mode = {"mode": None}

    def _set_active(mode):
        priv_mode["mode"] = mode
        if mode == "shield":
            btn_shield.configure(fg_color=CYAN, text_color="#0b0a18",
                                 font=("Segoe UI", 14, "bold"))
            btn_unshield.configure(fg_color=PANEL2, text_color=DIM,
                                   font=("Segoe UI", 14))
        else:
            btn_unshield.configure(fg_color=CYAN, text_color="#0b0a18",
                                   font=("Segoe UI", 14, "bold"))
            btn_shield.configure(fg_color=PANEL2, text_color=DIM,
                                 font=("Segoe UI", 14))

    def _run_priv():
        if priv_mode["mode"] == "shield":
            priv_info.configure(text="🔒 экранирую…", text_color=CYAN)
            _shield_inner()
        elif priv_mode["mode"] == "unshield":
            priv_info.configure(text="🔓 раскрываю…", text_color=CYAN)
            _unshield_inner()

    btn_shield = ctk.CTkButton(priv_row, text="🔒 Экранировать",
                               command=lambda: (_set_active("shield"),
                                                _run_priv()),
                               fg_color=PANEL2, hover_color=BORDER, text_color=DIM,
                               height=40, width=170, corner_radius=8)
    btn_shield.pack(side="left", padx=6)
    btn_unshield = ctk.CTkButton(priv_row, text="🔓 Раскрыть",
                                 command=lambda: (_set_active("unshield"),
                                                  _run_priv()),
                                 fg_color=PANEL2, hover_color=BORDER, text_color=DIM,
                                 height=40, width=170, corner_radius=8)
    btn_unshield.pack(side="left", padx=6)
    priv_info = ctk.CTkLabel(priv_card, text="Выберите действие для указанной суммы.",
                             text_color=DIM, font=("Consolas", 11),
                             wraplength=900, justify="left")
    priv_info.pack(anchor="w", padx=20, pady=(0, 6))
    ctk.CTkLabel(priv_card, text="Сумма экранирования = слайдер «Отправить». "
                                 "Ноты (rho/r) хранятся только в твоём "
                                 "wallet notes.json. Трата ноты раскрывает "
                                 "её сумму и связывает с тратой (честный "
                                 "no-zk Tier 2). После экранирования/раскрытия "
                                 "дождись блока (майнер должен смайнить).",
                 text_color=DIM, font=("Consolas", 10), wraplength=900,
                 justify="left").pack(anchor="w", padx=20, pady=(0, 12))

    # ============================ MINING PAGE ==================================
    mf = page_mining
    yield


    gpu_card = card(mf)
    gpu_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(gpu_card, text="Видеокарты и лимит мощности",
                 text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    gpu_frame = ctk.CTkScrollableFrame(gpu_card, fg_color="transparent",
                                       height=150)
    gpu_frame.pack(fill="x", padx=10, pady=6)
    gpu_vars = {}
    pl_vars = {}
    if not gpus:
        ctk.CTkLabel(gpu_frame, text="Видеокарты NVIDIA не обнаружены", text_color=DIM).pack(
            anchor="w", padx=12, pady=8)
    for g in gpus:
        row = ctk.CTkFrame(gpu_frame, fg_color="transparent")
        row.pack(fill="x", pady=4)
        var = ctk.BooleanVar(value=True)
        gpu_vars[str(g["index"])] = var
        ctk.CTkCheckBox(
            row, text=f"GPU {g['index']}:  {g['name']}  ({g['mem_mb']} MB)",
            variable=var, checkbox_width=22, checkbox_height=22,
            fg_color=PINK, hover_color=PINK_DARK).pack(side="left", padx=8)
        pl_row, plv, _ = slider_row(row, "W:", 0, 350, 0,
                                    fmt=lambda v: "—" if float(v) == 0
                                    else f"{int(v)} W", width=150)
        pl_row.pack(side="left", padx=(18, 0))
        pl_vars[str(g["index"])] = plv

    sliders_card = card(mf)
    sliders_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(sliders_card, text="Параметры майнинга", text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    cores_row, cores_var, _ = slider_row(
        sliders_card, "Ядра CPU:", 1, mining_core.cpu_count(),
        mining_core.cpu_count(), width=220)
    cores_row.pack(fill="x", padx=20, pady=4)
    batch_row, batch_var, _ = slider_row(
        sliders_card, "Партия попыток:", 10_000, 2_000_000, 200_000,
        fmt=lambda v: f"{int(v):,}".replace(",", " "), width=220)
    batch_row.pack(fill="x", padx=20, pady=4)
    ctk.CTkLabel(sliders_card, text="Майнинг: поиск нонсов CUDA-солвером "
                                    "через minejob живой ноды",
                 text_color=DIM, font=("Consolas", 11)).pack(
        anchor="w", padx=20, pady=(2, 12))

    log = ctk.CTkTextbox(mf, height=210, fg_color=BG,
                         font=("Consolas", 11), text_color=CYAN,
                         border_width=1, border_color=BORDER,
                         corner_radius=14)
    log.pack(fill="x", padx=8, pady=6)
    log.insert("0.0", "== Vice City miner console ==\n")

    miner_state = {"stop": threading.Event()}

    def on_line(line):
        log.insert("end", line + "\n")
        log.see("end")

    def start_mining():
        if not gm.MINER_EXE.exists():
            on_line("✗ CUDA-солвер не найден: " + str(gm.MINER_EXE))
            return
        miner_state["stop"].clear()
        commit = wallet_commit()
        batch = int(float(batch_var.get().replace(" ", "")))
        gpus_csv = ",".join(k for k, v in gpu_vars.items() if v.get()) or "0"

        def loop():
            on_line(f"▶ майнинг · GPU [{gpus_csv}] · партия {batch:,}")
            while not miner_state["stop"].is_set():
                try:
                    job = gm.http_json(node_url.get() +
                                       f"/api/minejob?commit={commit}")
                except Exception as e:
                    on_line(f"[нода недоступна: {e.__class__.__name__}] 3 с")
                    if miner_state["stop"].wait(3):
                        break
                    continue
                on_line(f"job {job['job_id']} h={job['height']} "
                        f"target {job['target'][:10]}…")
                try:
                    r = subprocess.run(
                        [str(gm.MINER_EXE), "mine", job["pow_header"],
                         job["seed_block"], job["target"], "0", str(batch)],
                        capture_output=True, text=True, timeout=3600,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        env={**os.environ,
                             "CUDA_VISIBLE_DEVICES": gpus_csv})
                except subprocess.TimeoutExpired:
                    on_line("  партия по таймауту — новый job")
                    continue
                out = r.stdout.strip()
                if not out.startswith("FOUND"):
                    on_line("  партия без решения — новый job")
                    continue
                _, nonce, solution = out.split()
                try:
                    res = gm.http_json(node_url.get() + "/api/submit",
                                       {"job_id": job["job_id"],
                                        "nonce": int(nonce),
                                        "solution": solution})
                    if "accepted" in res:
                        on_line(f"  ★ БЛОК ПРИНЯТ {res['accepted'][:16]}… "
                                f"nonce {nonce}")
                        root.after(0, refresh_balance)
                    else:
                        on_line(f"  отклонено: {res.get('error')}")
                except Exception as e:
                    on_line(f"  submit error: {e.__class__.__name__}")

        threading.Thread(target=loop, daemon=True).start()

    def stop_mining():
        miner_state["stop"].set()
        on_line("⏹ остановлено")

    mrow = ctk.CTkFrame(mf, fg_color="transparent")
    mrow.pack(pady=6)
    ctk.CTkButton(mrow, text="Запустить майнинг", command=start_mining,
                  fg_color=PINK, hover_color=PINK_DARK, text_color="#140B22",
                  font=("Segoe UI", 14, "bold"), height=42, width=220).pack(
        side="left", padx=8)
    ctk.CTkButton(mrow, text="Остановить", command=stop_mining,
                  fg_color=PANEL2, hover_color=BORDER, border_width=1,
                  border_color=BORDER, font=("Segoe UI", 14, "bold"),
                  height=42, width=130).pack(side="left", padx=8)

    # ============================ NODE PAGE ====================================
    nf = page_node
    yield


    ncard = card(nf)
    ncard.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(ncard, text="Параметры ноды", text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    node_path = ctk.StringVar(
        value=str((Path(sys.executable).parent if getattr(sys, "frozen", False) else
                   Path(__file__).resolve().parents[2] / "node" / "target" / "release") / "vicd.exe"))
    ctk.CTkEntry(ncard, textvariable=node_path, width=680,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)
    datadir = ctk.StringVar(value=str(APPDATA_DIR / "node"))
    ctk.CTkEntry(ncard, textvariable=datadir, width=680,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)
    rpc_row, rpc_var, _ = slider_row(ncard, "RPC порт:", 1024, 65535, 9332,
                                     width=220)
    rpc_row.pack(fill="x", padx=20, pady=4)
    p2p_row, p2p_var, _ = slider_row(ncard, "P2P порт:", 1024, 65535, 9333,
                                     width=220)
    p2p_row.pack(fill="x", padx=20, pady=4)

    node_state = {"p": None}
    node_pill = status_pill(nf)
    node_pill.pack(anchor="w", padx=8, pady=4)

    def poll_node():
        url = node_url.get()
        status = queue.Queue()
        def fetch():
            try:
                status.put(gm.http_json(url + "/api/info", timeout=3)["height"])
            except Exception:
                status.put(None)
        def apply():
            try:
                height = status.get_nowait()
            except queue.Empty:
                root.after(100, apply)
                return
            if url == node_url.get():
                online = height is not None
                short = "●  Нода онлайн" if online else "●  Нода офлайн"
                network_badge.configure(text=short, text_color=GREEN if online else DIM)
                node_pill.configure(text=f"{short} · {height}" if online else short,
                                    text_color=GREEN if online else DIM)
            root.after(5000, poll_node)
        threading.Thread(target=fetch, daemon=True).start()
        apply()

    def start_node():
        exe = node_path.get().strip()
        if not Path(exe).exists():
            on_line("✗ vicd не найден: " + exe)
            return
        rpc = int(float(rpc_var.get()))
        node_state["p"] = subprocess.Popen(
            [exe, "--datadir", datadir.get().strip(),
             "--rpc-port", str(rpc),
             "--p2p-port", str(int(float(p2p_var.get())))],
            creationflags=subprocess.CREATE_NO_WINDOW)
        node_url.set(f"http://127.0.0.1:{rpc}")
        on_line(f"▶ vicd запущен: rpc {rpc}, p2p {int(float(p2p_var.get()))}")

    def stop_node():
        p = node_state.get("p")
        if p and p.poll() is None:
            p.terminate()
            on_line("⏹ vicd остановлен")
        node_state["p"] = None

    nrow = ctk.CTkFrame(nf, fg_color="transparent")
    nrow.pack(pady=6)
    ctk.CTkButton(nrow, text="Запустить ноду", command=start_node,
                  fg_color=GOLD, hover_color=blend(GOLD, PANEL, .22), text_color="#0b0a18",
                  font=("Segoe UI", 14, "bold"), height=42, width=200).pack(
        side="left", padx=8)
    ctk.CTkButton(nrow, text="Остановить", command=stop_node,
                  fg_color=PANEL2, hover_color=BORDER, border_width=1,
                  border_color=BORDER, font=("Segoe UI", 14, "bold"),
                  height=42, width=130).pack(side="left", padx=8)

    # ============================ POOL PAGE ====================================
    pf = page_pool
    yield

    ctk.CTkLabel(pf, text="Свой майнинг-пул: майнеры подключают gpu_miner "
                          "к адресу пула; пул раздаёт jobs ноды, "
                          "перепроверяет решения и ведёт статы шаров.",
                 text_color=DIM, font=("Consolas", 12)).pack(
        anchor="w", padx=8, pady=(0, 8))

    hw = pool_mod.hardware_specs()
    gate = pool_mod.hardware_gate(hw, int(settings.get("pool_min_ram_gb", 96)),
                                  int(settings.get("pool_min_threads", 14)))
    hw_card = card(pf)
    hw_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(hw_card, text="ТРЕБОВАНИЯ К МОЩНОСТИ (пороги — слайдеры)",
                 text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    hw_pill = ctk.CTkLabel(
        hw_card,
        text=("✓ МОЩНОСТЬ ДОСТАТОЧНА" if gate["ok"] else
              "✗ НИЖЕ ПОРОГА — пул не запустится"),
        text_color=GREEN if gate["ok"] else RED,
        font=("Segoe UI", 14, "bold"), fg_color=PANEL2, corner_radius=10,
        height=34)
    hw_pill.pack(anchor="w", padx=20, pady=6)
    ram_row, ram_min_var, _ = slider_row(
        hw_card, "Мин. RAM, ГБ:", 0, 128, int(settings.get("pool_min_ram_gb",
                                                           96)), width=220)
    ram_row.pack(fill="x", padx=20, pady=4)
    thr_row, thr_min_var, _ = slider_row(
        hw_card, "Мин. потоков CPU:", 1, os.cpu_count() or 1,
        int(settings.get("pool_min_threads", 14)), width=220)
    thr_row.pack(fill="x", padx=20, pady=4)
    ctk.CTkLabel(hw_card, text=f"Факт: {hw['ram_gb']} ГБ RAM · "
                               f"{hw['threads']} потоков CPU",
                 text_color=CYAN, font=("Consolas", 13, "bold")).pack(
        anchor="w", padx=20, pady=(0, 12))

    pool_card = card(pf)
    pool_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(pool_card, text="Настройки пула", text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    pool_name_var = ctk.StringVar(
        value=settings.get("wallet_name", "My Vice Pool") + " Pool")
    ctk.CTkEntry(pool_card, textvariable=pool_name_var, width=420,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)
    port_row, pool_port_var, _ = slider_row(pool_card, "Порт пула:", 1024,
                                            65535,
                                            int(settings.get("pool_port",
                                                             9342)),
                                            width=220)
    port_row.pack(fill="x", padx=20, pady=4)

    # pool commission: percent of each found block's subsidy, accumulated
    # (integer amounts) and collected via the coinbase split at >= 1 VC
    fee_row, fee_pct_var, _ = slider_row(
        pool_card, "Комиссия пула, % от блока:", 0, 50,
        int(settings.get("pool_fee_percent_x10", 1)),  # 0.1% * 10
        fmt=lambda v: f"{v / 10:.1f}%", width=220)
    fee_row.pack(fill="x", padx=20, pady=4)
    ctk.CTkLabel(pool_card, text="Commit пула (куда идёт комиссия):",
                 text_color=DIM).pack(anchor="w", padx=20, pady=(4, 0))
    pool_fee_commit = ctk.StringVar(value=wallet_commit())
    ctk.CTkEntry(pool_card, textvariable=pool_fee_commit, width=660,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)

    pool_state = {"srv": None}
    pool_stats = ctk.CTkLabel(pool_card, text="пул не запущен",
                              text_color=DIM, font=("Consolas", 12))
    pool_stats.pack(anchor="w", padx=20, pady=6)

    def persist_pool():
        settings["pool_min_ram_gb"] = int(float(ram_min_var.get()))
        settings["pool_min_threads"] = int(float(thr_min_var.get()))
        settings["pool_port"] = int(float(pool_port_var.get()))
        theme_mod.save_settings(settings)

    def start_pool():
        persist_pool()
        specs = pool_mod.hardware_specs()
        g = pool_mod.hardware_gate(
            specs, settings["pool_min_ram_gb"], settings["pool_min_threads"])
        if not g["ok"]:
            pool_stats.configure(
                text=f"✗ гейт: {specs['ram_gb']} ГБ RAM / "
                     f"{specs['threads']} потоков ниже порога",
                text_color=RED)
            return
        fee_pct = float(fee_pct_var.get().replace("%", "")) / 10.0
        settings["pool_fee_percent_x10"] = int(fee_pct * 10)
        theme_mod.save_settings(settings)
        srv = pool_mod.PoolServer(node_url.get(),
                                  pool_name_var.get().strip(),
                                  settings["pool_port"],
                                  fee_commit=pool_fee_commit.get().strip(),
                                  fee_percent=fee_pct)
        try:
            srv.start()
        except OSError as e:
            pool_stats.configure(text=f"✗ порт занят ({e})", text_color=RED)
            return
        pool_state["srv"] = srv
        pool_stats.configure(
            text=f"● пул онлайн :{settings['pool_port']} · "
                 f"майнеры подключают gpu_miner --node http://<ip>:"
                 f"{settings['pool_port']}",
            text_color=GREEN)

    def stop_pool():
        if pool_state["srv"]:
            pool_state["srv"].stop()
            pool_state["srv"] = None
            pool_stats.configure(text="пул остановлен", text_color=DIM)

    def refresh_pool_stats():
        srv = pool_state.get("srv")
        if srv:
            try:
                s = gm.http_json(f"http://127.0.0.1:{settings['pool_port']}"
                                 f"/api/stats", timeout=3)
                pool_stats.configure(
                    text=f"● майнеры: {s['miners']} · шары: "
                         f"{sum(s['shares'].values())} · блоки: "
                         f"{s['blocks_found']} · комиссия пула: "
                         f"{s['fee_paid_total_vc']} VC "
                         f"(в накоплении {s['fee_debt_vc']})",
                    text_color=GREEN)
            except Exception:
                pass
        root.after(3000, refresh_pool_stats)

    prow = ctk.CTkFrame(pf, fg_color="transparent")
    prow.pack(pady=6)
    ctk.CTkButton(prow, text="Запустить пул", command=start_pool,
                  fg_color=CYAN, hover_color=blend(CYAN, PANEL, .22), text_color="#0b0a18",
                  font=("Segoe UI", 14, "bold"), height=42,
                  width=200).pack(side="left", padx=8)
    ctk.CTkButton(prow, text="Остановить", command=stop_pool,
                  fg_color=PANEL2, hover_color=BORDER, border_width=1,
                  border_color=BORDER, font=("Segoe UI", 14, "bold"),
                  height=42, width=130).pack(side="left", padx=8)

    # ============================ THEME PAGE ===================================
    tf = page_theme
    yield

    flight_card = card(tf)
    flight_card.pack(fill="x", padx=8, pady=6)
    animate = ctk.BooleanVar(value=settings.get("launch_flight", True))
    def save_flight():
        settings["launch_flight"] = animate.get()
        theme_mod.save_settings(settings)
    ctk.CTkSwitch(flight_card, text="Показывать полёт над побережьем при запуске",
                  variable=animate, command=save_flight, progress_color=PINK,
                  button_color=TEXT).pack(anchor="w", padx=18, pady=14)
    preset_card = card(tf)
    preset_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(preset_card, text="Цветовая тема",
                 text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 4))
    pr_row = ctk.CTkFrame(preset_card, fg_color="transparent")
    pr_row.pack(padx=20, pady=4)
    for key, pr in theme_mod.PRESETS.items():
        ctk.CTkButton(pr_row, text=pr["title"].split(" (")[0],
                      width=98, height=36,
                      fg_color=pr["accent"], hover_color=pr["accent2"],
                      text_color="#0b0a18",
                      command=lambda k=key, pr_cover=pr["cover"].split(":")[-1]: (
                          settings.update({"theme": k,
                                           "custom_colors": {}, "cover_palette": pr_cover}),
                          theme_mod.save_settings(settings),
                          restart_app())).pack(side="left", padx=6)

    color_card = card(tf)
    color_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(color_card, text="Свои цвета", text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 4))
    color_row = ctk.CTkFrame(color_card, fg_color="transparent")
    color_row.pack(padx=20, pady=4)

    def pick_color(field):
        import tkinter.colorchooser as cc
        _, hexcol = cc.askcolor(color=T.get(field, PINK))
        if hexcol:
            cc2 = dict(settings.get("custom_colors", {}))
            cc2[field] = hexcol
            settings.update({"theme": settings.get("theme", "vice"),
                             "custom_colors": cc2})
            theme_mod.save_settings(settings)
            restart_app()

    ctk.CTkButton(color_row, text="Основной акцент", width=170,
                  command=lambda: pick_color("accent"),
                  fg_color=PINK, text_color="#140B22").pack(side="left", padx=6)
    ctk.CTkButton(color_row, text="Второй акцент", width=170,
                  command=lambda: pick_color("accent2"),
                  fg_color=CYAN, text_color="#0b0a18").pack(side="left",
                                                            padx=6)
    ctk.CTkButton(color_row, text="Третий акцент", width=130,
                  command=lambda: pick_color("gold"),
                  fg_color=GOLD, text_color="#0b0a18").pack(side="left",
                                                            padx=6)

    cover_card = card(tf)
    cover_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(cover_card, text="Обложка кошелька", text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 4))
    cover_row = ctk.CTkFrame(cover_card, fg_color="transparent")
    cover_row.pack(padx=20, pady=4)
    for key in ["sunset", "ocean", "aurora", "noir", "sakura"]:
        ctk.CTkButton(cover_row, text={"sunset": "🌅", "ocean": "🌊",
                                       "aurora": "🌌", "noir": "🖤",
                                       "sakura": "🌸"}[key], width=64,
                      height=44,
                      command=lambda k=key: (
                          settings.update({"custom_cover": "",
                                           "cover_palette": k}),
                          theme_mod.save_settings(settings),
                          restart_app())).pack(side="left", padx=4)
    ctk.CTkButton(cover_row, text="Выбрать изображение", width=180, height=44,
                  command=lambda: pick_cover_file(), fg_color=PANEL2,
                  border_width=1, border_color=BORDER).pack(side="left",
                                                            padx=8)

    def pick_cover_file():
        import tkinter.filedialog as fd
        path = fd.askopenfilename(title="Выбери обложку",
                                  filetypes=[("Изображения",
                                              "*.png *.jpg *.jpeg *.bmp")])
        if path:
            try:
                theme_mod.set_custom_cover(path)
                settings["custom_cover"] = str(
                    theme_mod.COVERS_DIR / ("cover" + Path(path).suffix.lower()))
                theme_mod.save_settings(settings)
                restart_app()
            except Exception as ex:
                ctk.CTkLabel(tf, text=f"✗ {ex}", text_color=RED).pack()

    name_card = card(tf)
    name_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(name_card, text="Имя кошелька", text_color=TEXT,
                 font=("Segoe UI Semibold", 16)).pack(anchor="w", padx=20,
                                                     pady=(12, 4))
    name_var = ctk.StringVar(
        value=settings.get("wallet_name", "My Vice Wallet"))
    ctk.CTkEntry(name_card, textvariable=name_var, width=420,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)
    ctk.CTkLabel(name_card, text="Уникальность on-chain (регистрация имени "
                                 "нотой) — Tier-2 роадмап; сейчас имя "
                                 "локальное и уникально на устройстве.",
                 text_color=DIM, font=("Consolas", 11)).pack(
        anchor="w", padx=20, pady=(0, 12))

    def save_name():
        settings["wallet_name"] = name_var.get().strip() or "My Vice Wallet"
        theme_mod.save_settings(settings)
        wallet_name_lbl.configure(text=settings["wallet_name"])
        pool_name_var.set(settings["wallet_name"] + " Pool")

    ctk.CTkButton(name_card, text="Сохранить имя", command=save_name,
                  fg_color=PINK, hover_color=PINK_DARK, text_color="#140B22", height=36,
                  width=180).pack(anchor="w", padx=20, pady=(0, 14))

    yield

    # ============================ ABOUT PAGE ===================================
    af = page_about
    about_cover = Panorama(af, cover, BG, BG)
    about_cover.configure(height=round(190*work._get_widget_scaling()))
    about_cover.pack(fill="x", padx=8, pady=(0, 6))
    facts = card(af)
    facts.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(facts, text="Vice City (VC)", text_color=TEXT,
                 font=("Segoe UI Semibold", 20)).pack(anchor="w", padx=20, pady=(14, 4))
    for label, value in (
        ("Алгоритм", "OctetHash v0.3 · 4 ГиБ на старте, +0.5 ГиБ в год"),
        ("Смена ключа", "Каждый блок"),
        ("Подпись", "ML-DSA-65 · FIPS 204"),
        ("Приватность", "Одноразовые адреса ML-KEM и модель нот · Tier 1–2"),
        ("Сложность", "Оконный ретаргет ±4×, MTP(11), нижний порог · §9"),
        ("Спецификации", "docs/pow.md   /   docs/crypto.md"),
        ("Репозиторий", "github.com/helixn/octet"),
    ):
        row = ctk.CTkFrame(facts, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=4)
        ctk.CTkLabel(row, text=label, width=130, anchor="w", text_color=DIM).pack(side="left")
        ctk.CTkLabel(row, text=value, anchor="w", text_color=TEXT, wraplength=430,
                     justify="left").pack(side="left")

    show(first_page)

    def on_open():
        refresh_balance()
        poll_node()
        refresh_pool_stats()
        root.after_idle(refresh_notes)

    return on_open


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        return selftest()
    run_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Vice City — the Paradise Coin. Desktop wallet + mining + node control.

Design: sidebar navigation, neon-vice cards, sliders for every numeric
parameter. Run:            python -m app.vicecity.app
Headless test:             python -m app.vicecity.app --selftest
"""
import queue
import tkinter as tk
import os
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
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
import coast_ui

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
    import transfers
    import note_delivery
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

    def closed_keys_ready():
        if note_delivery.ensure_delivery_keys(holder["w"]):
            wallet_core.save_wallet(holder["w"])
        return note_delivery.DeliveryWallet.from_runtime(holder["w"])

    closed_addr_var = ctk.StringVar(value=closed_keys_ready().address())
    for label, var, message in (("Адрес кошелька", addr_var, "Адрес скопирован"),
                                ("Код для входящих платежей (commit)", commit_var, "Код скопирован"),
                                ("Закрытый адрес (для закрытых переводов)", closed_addr_var,
                                 "Закрытый адрес скопирован")):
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

    balance_revision = 0

    def refresh_balance():
        nonlocal balance_revision
        balance_revision += 1
        revision = balance_revision
        commit, url, vk = wallet_commit(), node_url.get(), holder["w"]["vk"].hex()
        balance_result = queue.Queue()
        def fetch():
            try:
                height = gm.http_json(url + "/api/info", timeout=4)["height"]
                balance = gm.http_json(url + "/api/balance?commit=" + commit, timeout=4)["balance"]
            except (OSError, ValueError, KeyError):
                balance_result.put((None, None, None, None))
                return
            try:  # silently open any encrypted deliveries addressed to us
                transfers.closed_scan(url, holder["w"])
            except (OSError, ValueError, KeyError, HTTPError):
                pass
            pool_summary = None
            try:  # Tier-3: silent pool rescan (only /api/pool/info + /api/pool/stream)
                transfers.pool_scan(url, holder["w"], transfers.pool_genesis_id(url))
                pool_summary = transfers.pool_spendable(holder["w"])
            except (OSError, ValueError, KeyError, HTTPError):
                pass
            try:
                inventory = transfers.note_inventory(url, vk)
            except (OSError, ValueError, KeyError):
                inventory = None
            balance_result.put((balance, height, inventory, pool_summary))
        def apply():
            if revision != balance_revision or commit != wallet_commit() or url != node_url.get():
                return
            try:
                balance, height, inventory, pool_summary = balance_result.get_nowait()
            except queue.Empty:
                root.after(80, apply)
                return
            if balance is None:
                bal_var.set("— VC")
                bal_sub.configure(text="Нода недоступна", text_color=DIM)
            else:
                bal_var.set(f"{balance:,} VC".replace(",", " "))
                bal_sub.configure(text=f"Блок {height}", text_color=GREEN)
                limit = max(1, int(balance))
                selected = min(int(send_slider.get()), int(balance))
                send_slider.configure(to=limit, number_of_steps=limit)
                send_slider.set(selected)
                send_amount_var.set(str(selected))
            display_notes(inventory, pool_summary)
        threading.Thread(target=fetch, daemon=True).start()
        apply()

    def refresh_wallet_ui():
        nonlocal commit_hex
        commit_hex = wallet_commit()
        commit_var.set(commit_hex)
        addr_var.set(holder["w"]["address"])
        qr_label.configure(image=qr_image())
        closed_addr_var.set(closed_keys_ready().address())
        set_closed_mode(False)
        bal_var.set("— VC")
        display_notes(None)
        send_info.configure(text="")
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
    send_card = card(wf)
    send_card.pack(fill="x", padx=8, pady=6)
    from market_view import MarketWindow
    market_window = None

    def open_market():
        nonlocal market_window
        if market_window is None or not market_window.winfo_exists():
            market_window = MarketWindow(root, T, APPDATA_DIR / "market-training" / (wallet_commit() + ".sqlite3"))
        market_window.deiconify()
        market_window.lift()
        market_window.focus_set()

    send_header = ctk.CTkFrame(send_card, fg_color="transparent")
    send_header.pack(fill="x", padx=20, pady=(12, 0))
    ctk.CTkLabel(send_header, text="Перевод VC", text_color=TEXT,
                 font=("Segoe UI Semibold", 17)).pack(side="left")
    ctk.CTkButton(send_header, text="Обмен  ↗", command=open_market,
                  width=106, height=30, fg_color=PANEL2, hover_color=BORDER,
                  text_color=CYAN, border_width=1, border_color=BORDER).pack(side="right")
    recv_lbl = ctk.CTkLabel(send_card, text="Код получателя (только для отправки)",
                            text_color=DIM)
    recv_lbl.pack(anchor="w", padx=20, pady=(4, 0))
    to_commit = ctk.StringVar()
    ctk.CTkEntry(send_card, textvariable=to_commit, font=("Consolas", 12),
                 fg_color=PANEL2, border_color=BORDER).pack(fill="x", padx=20, pady=4)
    send_row, send_amount_var, send_slider = slider_row(
        send_card, "Сумма, VC", 0, 1, 0, width=210, fmt=lambda v: str(int(v)))
    send_row.pack(fill="x", padx=20, pady=6)
    send_hint = ctk.CTkLabel(send_card, text="Экранирование создаёт ноту на выбранную сумму. "
                 "Раскрытие возвращает одну ноту целиком на ваш баланс.",
                 text_color=DIM, font=("Segoe UI", 12), wraplength=520, justify="left"
                 )
    send_hint.pack(anchor="w", padx=20, pady=(0, 6))

    busy = False
    next_note = None
    next_pool_note = None
    def controls():
        state = "disabled" if busy else "normal"
        send_btn.configure(state=state)
        closed_btn.configure(state=state)

    def display_notes(inventory, pool=None):
        nonlocal next_note, next_pool_note
        next_note = None
        next_pool_note = None
        if inventory is None:
            notes_lbl.configure(text="Статус нот недоступен. Проверьте подключение к ноде.",
                                text_color=DIM)
        else:
            totals = {"available": 0, "shielding": 0, "unshielding": 0, "unconfirmed": 0}
            for state, note in inventory:
                totals[state] += note["amount"]
                if state == "available" and next_note is None:
                    next_note = note
            parts = [f"Доступно к раскрытию: {totals['available']} VC"]
            for state, label in (("shielding", "Экранирование в очереди"),
                                 ("unshielding", "Раскрытие в очереди"),
                                 ("unconfirmed", "Нет подтверждения этой ноды")):
                if totals[state]:
                    parts.append(f"{label}: {totals[state]} VC")
            if next_note:
                parts.append("нажмите, чтобы раскрыть")
            # Tier-3: строка пула берётся из локальных записей notes.json
            pool_notes = [n for n in wallet_core.load_notes()
                          if n.get("pool") and not n.get("spent")
                          and n["vk_hex"] == holder["w"]["vk"].hex()]
            if pool_notes or pool:
                next_pool_note = max(pool_notes, key=lambda n: n["amount"],
                                     default=None)
                parts.append(f"В пуле: {sum(n['amount'] for n in pool_notes)} VC "
                             f"({len(pool_notes)} нот)")
                if next_pool_note and not next_note:
                    parts.append("нажмите, чтобы вывести из пула")
            notes_lbl.configure(text="   ·   ".join(parts),
                                text_color=CYAN if (next_note or next_pool_note) else DIM)
        controls()

    closed_mode = False

    def set_closed_mode(on):
        nonlocal closed_mode
        closed_mode = on
        to_commit.set("")
        if on:
            closed_btn.configure(text="Раскрыть перевод",
                                 fg_color=TEXT, hover_color=TEXT, text_color="#140B22",
                                 border_width=0, font=("Segoe UI", 14, "bold"))
            recv_lbl.configure(text="Закрытый адрес получателя (vcp1…)")
            send_hint.configure(text="Закрытый режим: «Отправить VC» тратит ноты внутри "
                                     "shielded-пула — сумм и адрес получателя наблюдатель "
                                     "не увидит. При нехватке пула кошелёк сначала "
                                     "пополнит его прозрачной отправкой самому себе.",
                                text_color=CYAN)
        else:
            closed_btn.configure(text="Закрыть перевод",
                                 fg_color=PANEL2, hover_color=BORDER, text_color=TEXT,
                                 border_width=1, font=("Segoe UI", 14))
            recv_lbl.configure(text="Код получателя (только для отправки)")
            send_hint.configure(text="Экранирование создаёт ноту на выбранную сумму. "
                                     "Раскрытие возвращает одну ноту целиком на ваш баланс.",
                                text_color=DIM)

    def submit(action):
        nonlocal busy, next_note, next_pool_note, balance_revision
        if busy or (action == "reveal" and next_note is None
                    and next_pool_note is None):
            return
        wallet, url = holder["w"], node_url.get()
        amount, dest = int(send_amount_var.get()), to_commit.get().strip()
        note, pool_note = next_note, next_pool_note
        sending_closed = action == "send" and closed_mode
        pool_exit_mode = action == "reveal" and note is None and pool_note is not None
        if sending_closed and not dest:
            send_info.configure(text="Введите закрытый адрес получателя (vcp1…).",
                                text_color=DIM)
            return
        busy = True
        balance_revision += 1
        controls()
        send_info.configure(
            text=("пул: доказательство генерируется…" if sending_closed else
                  "Готовим выход из пула…" if pool_exit_mode else
                  "Проверяем и отправляем транзакцию…"), text_color=DIM)
        result = queue.Queue()

        def work():
            try:
                if action == "reveal":
                    if pool_exit_mode:
                        genesis = transfers.pool_genesis_id(url)
                        txid, _info = transfers.pool_exit(
                            url, wallet, genesis, pool_note["commit_hex"],
                            pool_note["amount"], 0)
                        label = f"Выход из пула {pool_note['amount']} VC"
                    else:
                        txid = transfers.reveal(url, wallet, note)
                        label = f"Раскрытие {note['amount']} VC"
                elif sending_closed:
                    # Tier-3: трата внутри пула; нехватка пула закрывается
                    # прозрачным пополнением самому себе (журнал kind=2, fee 0).
                    if not transfers.pool_prove.available():
                        raise ValueError(transfers.pool_prove.UNAVAILABLE)
                    genesis = transfers.pool_genesis_id(url)
                    topped_up = max(0, amount - transfers.pool_spendable(wallet)["total"])
                    if topped_up:
                        transfers.pool_deposit(url, wallet, genesis, topped_up, 0)
                        deadline = time.monotonic() + 180
                        while transfers.pool_spendable(wallet)["total"] < amount \
                                and time.monotonic() < deadline:
                            time.sleep(3)
                            try:
                                transfers.pool_scan(url, wallet, genesis)
                            except (OSError, ValueError, KeyError, HTTPError):
                                pass
                    transfers.pool_send(url, wallet, genesis, dest, amount, 0)
                    prelude = (f"Не хватало пула — пополнили {topped_up} VC "
                               "прозрачно себе; " if topped_up else "")
                    result.put((f"{prelude}закрытый перевод {amount} VC ушёл "
                                f"в ноду · {dest[:12]}…", GREEN))
                    return
                else:
                    txid = transfers.transfer(url, wallet, amount, dest if action == "send" else None)
                    label = ("Перевод" if action == "send" else "Экранирование") + f" {amount} VC"
                result.put((f"{label} в очереди ноды. Ждём блок · {txid[:12]}…", GREEN))
            except HTTPError as error:
                result.put((f"Нода отклонила запрос (HTTP {error.code}). Обновите баланс.", RED))
            except (ValueError, OSError, KeyError) as error:
                message = (str(error) if type(error) is ValueError else
                           "Не удалось проверить результат операции. Проверьте ноду и баланс.")
                result.put((message, RED))
            except Exception as error:
                result.put((f"Ошибка кошелька ({type(error).__name__}). Проверьте баланс.", RED))

        def finish():
            nonlocal busy, next_note, next_pool_note
            try:
                message, color = result.get_nowait()
            except queue.Empty:
                root.after(60, finish)
                return
            busy = False
            next_note = None
            next_pool_note = None
            controls()
            if wallet is holder["w"] and url == node_url.get():
                send_info.configure(text=message, text_color=color)
            refresh_balance()

        threading.Thread(target=work, daemon=True).start()
        finish()

    actions = ctk.CTkFrame(send_card, fg_color="transparent")
    actions.pack(fill="x", padx=20, pady=(4, 6))
    send_btn = ctk.CTkButton(actions, text="Отправить VC", command=lambda: submit("send"),
                             fg_color=PINK, hover_color=PINK_DARK, text_color="#140B22",
                             font=("Segoe UI", 14, "bold"), height=40, width=180)
    closed_btn = ctk.CTkButton(actions, text="Закрыть перевод",
                               command=lambda: set_closed_mode(not closed_mode),
                               fg_color=PANEL2, hover_color=BORDER, border_color=BORDER,
                               border_width=1, text_color=TEXT, height=40, width=180)
    for col, button in enumerate((send_btn, closed_btn)):
        button.grid(row=0, column=col, sticky="ew", padx=(0, 7 if col == 0 else 0))
    notes_lbl = ctk.CTkLabel(send_card, text="Проверяем ноты…", text_color=DIM,
                             font=("Segoe UI", 12), wraplength=480, justify="left")
    notes_lbl.pack(anchor="w", padx=20)
    for reveal_target in (notes_lbl, *notes_lbl.winfo_children()):
        reveal_target.bind("<Button-1>", lambda _e: submit("reveal"))
    send_info = ctk.CTkLabel(send_card, text="", height=18, text_color=TEXT,
                             font=("Segoe UI", 12), wraplength=480, justify="left")
    send_info.pack(anchor="w", padx=20, pady=(0, 8))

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

    last_chain_state = object()

    def poll_node():
        url = node_url.get()
        status = queue.Queue()
        def fetch():
            try:
                status.put(gm.http_json(url + "/api/info", timeout=3))
            except Exception:
                status.put(None)
        def apply():
            nonlocal last_chain_state
            try:
                info = status.get_nowait()
            except queue.Empty:
                root.after(100, apply)
                return
            if url == node_url.get():
                online = info is not None
                height = info["height"] if online else None
                chain_state = (url, height, info.get("tip"), info.get("mempool")) if online else None
                if chain_state != last_chain_state:
                    last_chain_state = chain_state
                    refresh_balance()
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
        poll_node()
        refresh_pool_stats()

    return on_open


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        return selftest()
    run_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

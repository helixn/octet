"""Vice City — the Paradise Coin. Desktop wallet + mining + node control.

Design: sidebar navigation, neon-vice cards, sliders for every numeric
parameter. Run:            python -m app.vicecity.app
Headless test:             python -m app.vicecity.app --selftest
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

if getattr(sys, "frozen", False):          # PyInstaller
    ASSETS = Path(getattr(sys, "_MEIPASS")) / "vicecity_assets"
else:
    ASSETS = Path(__file__).resolve().parent / "assets"
sys.path.insert(0, str(Path(__file__).resolve().parent))  # sibling modules

import customtkinter as ctk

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


def ensure_assets():
    import art
    return art.ensure_all()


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
               progress=PINK, button=CYAN):
    """Label — slider — live value. Returns (frame, StringVar, slider)."""
    row = ctk.CTkFrame(parent, fg_color="transparent")
    var = ctk.StringVar(value=fmt(init))

    def on_change(v):
        var.set(fmt(float(v)))

    ctk.CTkLabel(row, text=label, text_color=DIM, anchor="w",
                 width=150).pack(side="left")
    slider = ctk.CTkSlider(row, from_=frm, to=to, width=width,
                           number_of_steps=max(1, int(to - frm)),
                           progress_color=progress, button_color=button,
                           button_hover_color=PINK, command=on_change)
    slider.set(init)
    slider.pack(side="left", padx=10)
    val = ctk.CTkLabel(row, text=fmt(init), text_color=CYAN, width=90,
                       font=("Consolas", 12))
    val.pack(side="left")
    return row, var, slider


def status_pill(parent):
    return ctk.CTkLabel(parent, text="● офлайн", text_color=RED,
                        font=("Consolas", 13, "bold"),
                        fg_color=PANEL2, corner_radius=12, width=190,
                        height=30)


# --- GUI ---------------------------------------------------------------------
def run_gui() -> None:
    import theme as theme_mod
    settings = theme_mod.load_settings()
    T = theme_mod.effective_theme(settings)
    # live colors for this UI session (restart applies edits)
    globals()["PINK"] = T["accent"]
    globals()["CYAN"] = T["accent2"]
    globals()["GOLD"] = T["gold"]
    globals()["BG"] = T["bg"]
    globals()["PANEL"] = T["panel"]
    globals()["PANEL2"] = T["panel2"]
    globals()["BORDER"] = T["border"]
    globals()["DIM"] = T["dim"]
    globals()["GREEN"] = T["green"]
    globals()["RED"] = T["red"]
    globals()["THEME"] = T
    palette = settings.get("theme", "vice")
    # user custom colors override
    if settings.get("custom_colors"):
        T.update(settings["custom_colors"])
        globals()["PINK"] = T["accent"]
        globals()["CYAN"] = T["accent2"]
        globals()["GOLD"] = T["gold"]
        globals()["BG"] = T["bg"]
        globals()["PANEL"] = T["panel"]
        globals()["PANEL2"] = T["panel2"]
        globals()["BORDER"] = T["border"]
        globals()["DIM"] = T["dim"]

    assets = ensure_assets()
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")

    from PIL import Image
    import hashlib
    import wallet_core
    import mining_core
    import gpu_miner as gm
    import pool as pool_mod
    import psutil_free_specs as specs_mod

    holder = {"w": wallet_core.load_or_create_wallet()}

    def wallet_commit() -> str:
        return hashlib.blake2b(holder["w"]["vk"], digest_size=32).hexdigest()

    root = ctk.CTk()
    root.withdraw()
    root.title("Vice City Wallet")
    try:
        root.iconbitmap(str(assets["icon"]))
    except Exception:
        pass

    # --- splash ---------------------------------------------------------------
    splash = ctk.CTkToplevel(root)
    splash.overrideredirect(True)
    img = ctk.CTkImage(Image.open(assets["splash"]), size=(900, 520))
    ctk.CTkLabel(splash, image=img, text="").pack()
    pvar = ctk.StringVar(value="Загрузка кошелька…")
    ctk.CTkLabel(splash, textvariable=pvar, text_color=CYAN,
                 font=("Consolas", 14)).place(x=30, y=470)
    splash.update_idletasks()
    sw, sh = splash.winfo_screenwidth(), splash.winfo_screenheight()
    splash.geometry("900x520+%d+%d" % ((sw - 900) // 2, (sh - 520) // 2))
    splash.attributes("-topmost", True)
    steps = ["Открытие ключей ML-DSA-65…", "Адрес vc1 готов ✓",
             "Рендер райского острова…"]
    si = [0]

    def step():
        if si[0] < len(steps):
            pvar.set(steps[si[0]])
            si[0] += 1
            splash.after(650, step)
        else:
            splash.destroy()
            root.deiconify()
            root.geometry("1040x700")
            root.eval("tk::PlaceWindow . center")

    splash.after(450, step)

    # --- layout: banner + sidebar + pages --------------------------------------
    banner = ctk.CTkImage(Image.open(assets["banner"]), size=(1008, 175))
    ctk.CTkLabel(root, image=banner, text="").pack(fill="x")

    body = ctk.CTkFrame(root, fg_color=BG)
    body.pack(fill="both", expand=True)

    sidebar = ctk.CTkFrame(body, fg_color=PANEL, width=210, corner_radius=0)
    sidebar.pack(side="left", fill="y")
    wallet_name_lbl = ctk.CTkLabel(
        sidebar, text="🏷 " + settings.get("wallet_name", "My Vice Wallet"),
        text_color=CYAN, font=("Consolas", 12, "bold"), wraplength=180)
    wallet_name_lbl.pack(fill="x", padx=14, pady=(2, 8))

    pages_host = ctk.CTkFrame(body, fg_color=BG)
    pages_host.pack(side="left", fill="both", expand=True, padx=14, pady=10)

    nav_buttons = {}
    page_frames = {}

    def show(name):
        for n, f in page_frames.items():
            if n == name:
                f.pack(fill="both", expand=True)
            else:
                f.pack_forget()
        for n, b in nav_buttons.items():
            active = (n == name)
            b.configure(fg_color=PINK if active else "transparent",
                        text_color="#ffffff" if active else DIM,
                        font=("Segoe UI", 14, "bold" if active else "normal"))

    def add_nav(label):
        b = ctk.CTkButton(sidebar, text=label, anchor="w", height=46,
                          corner_radius=10, font=("Segoe UI", 14),
                          fg_color="transparent", text_color=TEXT,
                          hover_color=PANEL2,
                          command=lambda: show(label))
        b.pack(fill="x", padx=12, pady=6)
        nav_buttons[label] = b
        page_frames[label] = ctk.CTkScrollableFrame(pages_host, fg_color=BG)
        return page_frames[label]

    page_wallet = add_nav("💰  Кошелёк")
    page_mining = add_nav("⛏  Майнинг")
    page_node = add_nav("🌐  Нода")
    page_pool = add_nav("🏊  Пул")
    page_theme = add_nav("🎨  Оформление")
    page_about = add_nav("ℹ  О монете")

    node_url = ctk.StringVar(value="http://127.0.0.1:9332")

    # ============================ WALLET PAGE ==================================
    wf = page_wallet
    ctk.CTkLabel(wf, text="Кошелёк", font=("Segoe UI", 28, "bold"),
                 text_color=PINK).pack(anchor="w", padx=8, pady=(6, 10))

    addr_card = card(wf)
    addr_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(addr_card, text="АДРЕС", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
                                                     pady=(14, 0))
    addr_var = ctk.StringVar(value=holder["w"]["address"])
    ctk.CTkEntry(addr_card, textvariable=addr_var, width=660,
                 font=("Consolas", 12), state="readonly",
                 fg_color=PANEL2, border_color=BORDER).pack(anchor="w",
                                                            padx=20, pady=4)
    ctk.CTkLabel(addr_card,
                 text="ML-DSA-65 (FIPS 204) · quantum-safe · "
                      f"ключи: {APPDATA_DIR / 'wallet.json'}",
                 text_color=DIM, font=("Consolas", 11)).pack(
        anchor="w", padx=20, pady=(0, 6))

    bal_card = card(wf)
    bal_card.pack(fill="x", padx=8, pady=6)
    coin_img = ctk.CTkImage(Image.open(assets["coin"]), size=(84, 84))
    ctk.CTkLabel(bal_card, image=coin_img, text="").pack(side="left",
                                                         padx=24, pady=16)
    bal_var = ctk.StringVar(value="— VC")
    ctk.CTkLabel(bal_card, textvariable=bal_var, font=("Segoe UI", 34, "bold"),
                 text_color=GOLD).pack(side="left", padx=8)
    ctk.CTkLabel(bal_card, text="VC · Vice City", text_color=DIM).pack(
        side="left", padx=(0, 18), pady=(0, 26))

    bal_sub = ctk.CTkLabel(bal_card, text="баланс из ноды", text_color=DIM,
                           font=("Consolas", 11))
    bal_sub.pack(side="left", padx=6, pady=(0, 30))

    qr_path = APPDATA_DIR / "address_qr.png"
    import art as _art
    _art.make_qr(qr_path, holder["w"]["address"])
    qr_img = ctk.CTkImage(Image.open(qr_path), size=(150, 150))
    ctk.CTkLabel(bal_card, image=qr_img, text="").pack(side="right", padx=20,
                                                       pady=10)

    node_proc = {"p": None}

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
        try:
            commit = wallet_commit()
            info = gm.http_json(node_url.get() + "/api/info", timeout=4)
            bal = gm.http_json(node_url.get() + "/api/balance?commit=" + commit,
                               timeout=4)
            bal_var.set(f"{bal['balance']} VC")
            bal_sub.configure(text=f"нода онлайн · высота {info['height']}",
                              text_color=GREEN)
        except Exception as e:
            bal_var.set("— VC")
            bal_sub.configure(text=f"нода недоступна ({e.__class__.__name__})",
                              text_color=RED)

    commit_hex = wallet_commit()
    commit_var = ctk.StringVar(value=commit_hex)
    ctk.CTkLabel(addr_card, text="КОД ДЛЯ ВХОДЯЩИХ ПЛАТЕЖЕЙ (commit):",
                 text_color=CYAN, font=("Consolas", 12, "bold")).pack(
        anchor="w", padx=20, pady=(8, 0))
    ctk.CTkEntry(addr_card, textvariable=commit_var, width=660,
                 font=("Consolas", 12), state="readonly",
                 fg_color=PANEL2, border_color=BORDER).pack(anchor="w",
                                                            padx=20, pady=4)

    def copy_commit():
        root.clipboard_clear()
        root.clipboard_append(commit_hex)
        copy_info.configure(text="✓ commit скопирован")

    def copy_addr():
        root.clipboard_clear()
        root.clipboard_append(holder["w"]["address"])
        copy_info.configure(text="✓ адрес скопирован в буфер")

    brow = ctk.CTkFrame(wf, fg_color="transparent")
    brow.pack(anchor="w", padx=8, pady=8)
    ctk.CTkButton(brow, text="Скопировать адрес", command=copy_addr,
                  fg_color=PINK, hover_color=PINK_DARK, height=38).pack(
        side="left", padx=6)
    ctk.CTkButton(brow, text="⟳ Обновить баланс", command=refresh_balance,
                  fg_color=PANEL2, hover_color=PANEL, height=38,
                  border_width=1, border_color=BORDER).pack(side="left",
                                                            padx=6)
    ctk.CTkButton(brow, text="Скопировать commit", command=copy_commit,
                  fg_color=PANEL2, hover_color=PANEL, height=38,
                  border_width=1, border_color=BORDER).pack(side="left",
                                                            padx=6)
    copy_info = ctk.CTkLabel(wf, text="", text_color=GREEN,
                             font=("Consolas", 11))
    copy_info.pack(anchor="w", padx=10)


    # ------------------------ cold wallet --------------------------------------
    def refresh_wallet_ui():
        addr_var.set(holder["w"]["address"])
        _art.make_qr(qr_path, holder["w"]["address"])
        new_qr = ctk.CTkImage(Image.open(qr_path), size=(150, 150))
        for wdg in bal_card.pack_slaves():
            try:
                if wdg.cget("image"):
                    wdg.configure(image=new_qr)
                    break
            except Exception:
                pass
        copy_info.configure(text="✓ кошелёк обновлён")

    def save_cold(cold):
        import tkinter.messagebox as mb
        if WALLET_FILE.exists():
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
                      fg_color=PINK, hover_color=PINK_DARK,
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
                      fg_color=PINK, hover_color=PINK_DARK,
                      font=("Segoe UI", 14, "bold"), height=40,
                      width=220).pack(pady=10)

    cold_card = card(wf)
    cold_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(cold_card, text="ХОЛОДНЫЙ КОШЕЛЁК · 24 слова "
                                 "(BIP-39 → ML-DSA seed)", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    ctk.CTkLabel(cold_card, text="24 слова = 256 бит энтропии = seed ключей. "
                                 "Одни и те же слова на любом устройстве "
                                 "восстанавливают тот же vc1-адрес. Слова не "
                                 "хранятся в файле кошелька.",
                 text_color=DIM, font=("Consolas", 11)).pack(
        anchor="w", padx=20, pady=(2, 6))
    cold_row = ctk.CTkFrame(cold_card, fg_color="transparent")
    cold_row.pack(pady=(4, 14))
    ctk.CTkButton(cold_row, text="🆕 Создать холодный кошелёк",
                  command=create_cold_dialog, fg_color=PINK,
                  hover_color=PINK_DARK, height=40).pack(side="left", padx=8)
    ctk.CTkButton(cold_row, text="🔑 Восстановить из слов",
                  command=restore_dialog, fg_color=PANEL2,
                  hover_color=PANEL, height=40, border_width=1,
                  border_color=BORDER).pack(side="left", padx=8)

    # ------------------------ send ---------------------------------------------
    from dilithium_py.ml_dsa import ML_DSA_65 as _py_dsa
    send_card = card(wf)
    send_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(send_card, text="ОТПРАВИТЬ (Tier 0 · прозрачная транзакция)",
                 text_color=CYAN, font=("Consolas", 12, "bold")).pack(
        anchor="w", padx=20, pady=(12, 0))
    ctk.CTkLabel(send_card, text="Commit получателя (из его кошелька):",
                 text_color=DIM).pack(anchor="w", padx=20, pady=(4, 0))
    to_commit = ctk.StringVar()
    ctk.CTkEntry(send_card, textvariable=to_commit, width=660,
                 font=("Consolas", 12), fg_color=PANEL2,
                 border_color=BORDER).pack(anchor="w", padx=20, pady=4)
    send_row, send_amount_var, _ = slider_row(
        send_card, "Сумма VC:", 0, 1, 0, width=240)  # to=1 until balance known
    send_row.pack(fill="x", padx=20, pady=6)

    def update_send_max():
        try:
            bal = gm.http_json(node_url.get() + "/api/balance?commit="
                               + commit_hex, timeout=4)
            bal_val = int(bal["balance"])
        except Exception:
            bal_val = 0
        send_amount_var.set(str(min(bal_val, 10_000_000)))
        for wdg in send_row.pack_slaves():
            if isinstance(wdg, ctk.CTkSlider):
                wdg.configure(to=max(1, bal_val),
                              number_of_steps=max(1, bal_val))
                wdg.set(min(bal_val, 10_000_000))

    ctk.CTkLabel(send_card, text="Подпись локально твоим ML-DSA-65 ключом; "
                                 "канонизация txid — на ноде (Rust)",
                 text_color=DIM, font=("Consolas", 11)).pack(
        anchor="w", padx=20, pady=(0, 8))

    def do_send():
        try:
            dst = to_commit.get().strip()
            if len(dst) != 64:
                copy_info.configure(text="✗ commit получателя = 64 hex-символа")
                return
            all_utxos = gm.http_json(node_url.get() + "/api/utxos?commit="
                                     + commit_hex, timeout=5)["utxos"]
            if not all_utxos:
                copy_info.configure(text="✗ нет средств (нода офлайн?)")
                return
            amount = int(float(send_amount_var.get()))
            # largest-first until covered, capped at 50 inputs (block size)
            utxos = sorted(all_utxos, key=lambda u: -u["amount"])[:50]
            total = sum(u["amount"] for u in utxos)
            if total < amount:
                copy_info.configure(text=f"✗ крупные UTXO не покрывают "
                                         f"{amount} (всего {total})")
                return
            amount = int(float(send_amount_var.get()))
            if amount <= 0 or amount > total:
                copy_info.configure(text=f"✗ сумма вне диапазона 0…{total}")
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
                copy_info.configure(text=f"✓ отправлено {amount} VC · "
                                         f"tx {res['accepted'][:12]}…")
                root.after(300, refresh_balance)
            else:
                copy_info.configure(text=f"✗ отклонено: {res.get('error')}")
        except Exception as e:
            copy_info.configure(text=f"✗ {e.__class__.__name__}: {e}")

    ctk.CTkButton(send_card, text="➤ ОТПРАВИТЬ", command=do_send,
                  fg_color=PINK, hover_color=PINK_DARK,
                  font=("Segoe UI", 14, "bold"), height=42, width=200).pack(
        pady=(2, 14))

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

    refresh_notes()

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

    priv_amount_row, priv_amount_var, _ = slider_row(
        priv_card, "Сумма, VC:", 0, 1, 0, width=220)
    priv_amount_row.pack(fill="x", padx=20, pady=4)

    def _update_priv_max():
        try:
            bal = gm.http_json(node_url.get() + "/api/balance?commit="
                               + commit_hex, timeout=3)["balance"]
            for wdg in priv_amount_row.pack_slaves():
                if isinstance(wdg, ctk.CTkSlider):
                    wdg.configure(to=max(1, bal),
                                  number_of_steps=max(1, bal))
                    wdg.set(min(bal, 10_000_000))
            priv_amount_var.set(str(min(bal, 10_000_000)))
        except Exception:
            pass

    priv_row = ctk.CTkFrame(priv_card, fg_color="transparent")
    priv_row.pack(pady=(4, 6))
    priv_mode = {"mode": None}

    def _set_active(mode):
        priv_mode["mode"] = mode
        WHITE_BG = "#ffffff"
        BLACK_BG = "#111111"
        if mode == "shield":
            btn_shield.configure(fg_color=WHITE_BG, text_color="#0b0a18",
                                 font=("Segoe UI", 14, "bold"))
            btn_unshield.configure(fg_color=BLACK_BG, text_color=DIM,
                                   font=("Segoe UI", 14))
        else:
            btn_unshield.configure(fg_color=WHITE_BG, text_color="#0b0a18",
                                   font=("Segoe UI", 14, "bold"))
            btn_shield.configure(fg_color=BLACK_BG, text_color=DIM,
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
                               fg_color="#111111", text_color=DIM,
                               height=40, width=170, corner_radius=8)
    btn_shield.pack(side="left", padx=6)
    btn_unshield = ctk.CTkButton(priv_row, text="🔓 Раскрыть",
                                 command=lambda: (_set_active("unshield"),
                                                  _run_priv()),
                                 fg_color="#111111", text_color=DIM,
                                 height=40, width=170, corner_radius=8)
    btn_unshield.pack(side="left", padx=6)
    priv_info = ctk.CTkLabel(priv_card, text="Нажми кнопку — белая = режим выбран",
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
    ctk.CTkLabel(mf, text="Майнинг", font=("Segoe UI", 28, "bold"),
                 text_color=CYAN).pack(anchor="w", padx=8, pady=(6, 10))

    gpus = mining_core.list_gpus()
    gpu_card = card(mf)
    gpu_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(gpu_card, text="КАРТЫ · power limit, W (0 = без лимита)",
                 text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    gpu_frame = ctk.CTkScrollableFrame(gpu_card, fg_color="transparent",
                                       height=150)
    gpu_frame.pack(fill="x", padx=10, pady=6)
    gpu_vars = {}
    pl_vars = {}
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
    ctk.CTkLabel(sliders_card, text="ПАРАМЕТРЫ", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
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

    log = ctk.CTkTextbox(mf, height=210, fg_color="#0d0a20",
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
    ctk.CTkButton(mrow, text="🚀 ЗАПУСТИТЬ МАЙНИНГ", command=start_mining,
                  fg_color=PINK, hover_color=PINK_DARK,
                  font=("Segoe UI", 14, "bold"), height=42, width=220).pack(
        side="left", padx=8)
    ctk.CTkButton(mrow, text="⏹ СТОП", command=stop_mining,
                  fg_color=PANEL2, hover_color="#3a2f66", border_width=1,
                  border_color=BORDER, font=("Segoe UI", 14, "bold"),
                  height=42, width=130).pack(side="left", padx=8)

    # ============================ NODE PAGE ====================================
    nf = page_node
    ctk.CTkLabel(nf, text="Нода", font=("Segoe UI", 28, "bold"),
                 text_color=GOLD).pack(anchor="w", padx=8, pady=(6, 10))

    ncard = card(nf)
    ncard.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(ncard, text="ПАРАМЕТРЫ НОДЫ (vicd)", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
                                                     pady=(12, 0))
    node_path = ctk.StringVar(
        value=str(Path(__file__).resolve().parents[2] / "node" / "target"
                  / "release" / "vicd.exe"))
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
        while True:
            try:
                info = gm.http_json(node_url.get() + "/api/info", timeout=3)
                node_pill.after(0, lambda i=info: node_pill.configure(
                    text=f"● онлайн · h {i['height']}", text_color=GREEN))
            except Exception:
                node_pill.after(0, lambda: node_pill.configure(
                    text="● офлайн", text_color=RED))
            time.sleep(5)

    threading.Thread(target=poll_node, daemon=True).start()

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
    ctk.CTkButton(nrow, text="▶ ЗАПУСТИТЬ НОДУ", command=start_node,
                  fg_color=GOLD, hover_color="#d8a020", text_color="#0b0a18",
                  font=("Segoe UI", 14, "bold"), height=42, width=200).pack(
        side="left", padx=8)
    ctk.CTkButton(nrow, text="⏹ СТОП", command=stop_node,
                  fg_color=PANEL2, hover_color="#3a2f66", border_width=1,
                  border_color=BORDER, font=("Segoe UI", 14, "bold"),
                  height=42, width=130).pack(side="left", padx=8)

    # ============================ POOL PAGE ====================================
    pf = page_pool
    ctk.CTkLabel(pf, text="Пул", font=("Segoe UI", 28, "bold"),
                 text_color=CYAN).pack(anchor="w", padx=8, pady=(6, 10))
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
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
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
    ctk.CTkLabel(pool_card, text="НАСТРОЙКИ ПУЛА", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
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
    ctk.CTkButton(prow, text="▶ ЗАПУСТИТЬ ПУЛ", command=start_pool,
                  fg_color=CYAN, hover_color="#00b0cc", text_color="#0b0a18",
                  font=("Segoe UI", 14, "bold"), height=42,
                  width=200).pack(side="left", padx=8)
    ctk.CTkButton(prow, text="⏹ СТОП", command=stop_pool,
                  fg_color=PANEL2, hover_color="#3a2f66", border_width=1,
                  border_color=BORDER, font=("Segoe UI", 14, "bold"),
                  height=42, width=130).pack(side="left", padx=8)

    # ============================ THEME PAGE ===================================
    tf = page_theme
    ctk.CTkLabel(tf, text="Оформление", font=("Segoe UI", 28, "bold"),
                 text_color=PINK).pack(anchor="w", padx=8, pady=(6, 10))
    ctk.CTkLabel(tf, text="Цвета, обложка и имя кошелька. «Применить» "
                          "перезапускает окно с новой темой.",
                 text_color=DIM, font=("Consolas", 12)).pack(
        anchor="w", padx=8, pady=(0, 8))

    preset_card = card(tf)
    preset_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(preset_card, text="ТЕМЫ (пресеты + палитры обложки)",
                 text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
                                                     pady=(12, 4))
    pr_row = ctk.CTkFrame(preset_card, fg_color="transparent")
    pr_row.pack(padx=20, pady=4)
    for key, pr in theme_mod.PRESETS.items():
        ctk.CTkButton(pr_row, text=pr["title"].split(" (")[0],
                      width=130, height=40,
                      fg_color=pr["accent"], hover_color=pr["accent2"],
                      text_color="#0b0a18",
                      command=lambda k=key: (
                          settings.update({"theme": k,
                                           "custom_colors": {}}),
                          theme_mod.save_settings(settings),
                          restart_app())).pack(side="left", padx=6)

    color_card = card(tf)
    color_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(color_card, text="СВОИ ЦВЕТА", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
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

    ctk.CTkButton(color_row, text="Акцент (розовый)", width=170,
                  command=lambda: pick_color("accent"),
                  fg_color=PINK).pack(side="left", padx=6)
    ctk.CTkButton(color_row, text="Второй (циан)", width=170,
                  command=lambda: pick_color("accent2"),
                  fg_color=CYAN, text_color="#0b0a18").pack(side="left",
                                                            padx=6)
    ctk.CTkButton(color_row, text="Золото", width=140,
                  command=lambda: pick_color("gold"),
                  fg_color=GOLD, text_color="#0b0a18").pack(side="left",
                                                            padx=6)

    cover_card = card(tf)
    cover_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(cover_card, text="ОБЛОЖКА", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
                                                     pady=(12, 4))
    cover_row = ctk.CTkFrame(cover_card, fg_color="transparent")
    cover_row.pack(padx=20, pady=4)
    for key in ["sunset", "ocean", "aurora", "noir", "sakura"]:
        ctk.CTkButton(cover_row, text={"sunset": "🌅", "ocean": "🌊",
                                       "aurora": "🌌", "noir": "🖤",
                                       "sakura": "🌸"}[key], width=64,
                      height=44,
                      command=lambda k=key: (
                          theme_mod.set_custom_cover.__self__ if False else
                          settings.update({"custom_cover": "",
                                           "theme": k}),
                          theme_mod.save_settings(settings),
                          restart_app())).pack(side="left", padx=4)
    ctk.CTkButton(cover_row, text="📁 Своя картинка", width=180, height=44,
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
                    theme_mod.COVERS_DIR / ("cover" + Path(path).suffix))
                theme_mod.save_settings(settings)
                restart_app()
            except Exception as ex:
                ctk.CTkLabel(tf, text=f"✗ {ex}", text_color=RED).pack()

    name_card = card(tf)
    name_card.pack(fill="x", padx=8, pady=6)
    ctk.CTkLabel(name_card, text="ИМЯ КОШЕЛЬКА (локальное, видно в сайдбаре "
                                 "и пуле)", text_color=TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=20,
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
        wallet_name_lbl.configure(text="🏷 " + settings["wallet_name"])
        pool_name_var.set(settings["wallet_name"] + " Pool")

    ctk.CTkButton(name_card, text="Сохранить имя", command=save_name,
                  fg_color=PINK, hover_color=PINK_DARK, height=36,
                  width=180).pack(anchor="w", padx=20, pady=(0, 14))

    # ============================ ABOUT PAGE ===================================
    af = page_about
    ctk.CTkLabel(af, text="VICE CITY (VC)", font=("Segoe UI", 36, "bold"),
                 text_color=GOLD).pack(pady=(26, 4))
    for ln in (
        "PoW: OctetHash v0.3 — 4 ГиБ датасет, re-key каждый блок, +2 ГиБ/год",
        "Криптография: ML-DSA-65 (FIPS 204) — квантово-стойкая с рождения",
        "Приватность: одноразовые адреса (ML-KEM), модель нот — Tier 1→2",
        "Ретаргет: оконный ±4x, MTP(11), пол сложности — §9",
        "",
        "Спека: docs/pow.md · Крипта: docs/crypto.md",
        "Репозиторий: github.com/helixn/octet",
    ):
        ctk.CTkLabel(af, text=ln, text_color=DIM,
                     font=("Consolas", 12)).pack(pady=2)

    def restart_app():
        root.destroy()
        run_gui()

    # custom user cover overrides the built-in banner
    cover_file = theme_mod.active_cover_path(settings)
    if cover_file is not None:
        try:
            custom_banner = ctk.CTkImage(Image.open(cover_file),
                                         size=(1008, 175))
            for wdg in root.pack_slaves():
                if isinstance(wdg, ctk.CTkLabel) and wdg.cget("image"):
                    wdg.configure(image=custom_banner)
                    break
        except Exception:
            pass

    show("💰  Кошелёк")
    root.after(300, refresh_balance)
    root.after(500, _update_priv_max)
    refresh_pool_stats()
    root.mainloop()


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        return selftest()
    run_gui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

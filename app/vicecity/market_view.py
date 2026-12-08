"""VC/USDT order book. The training book exists in a local simulated account."""
from decimal import Decimal
import re
import tkinter as tk
from tkinter import ttk

import customtkinter as ctk

from market_book import CREATOR_FEE_BPS, Settlement, TrainingBook, quote_units, usdt


def price_text(price):
    whole, _, fraction = format(price, "f").partition(".")
    return whole + "," + fraction.rstrip("0").ljust(2, "0")


class MarketWindow(ctk.CTkToplevel):
    def __init__(self, parent, palette, account_path=None):
        super().__init__(parent)
        self.title("Vice City · Обмен VC/USDT")
        self.configure(fg_color=palette["bg"])
        self.transient(parent)
        self.geometry("760x590")
        self.minsize(630, 510)
        self.colors = p = palette
        self.training = TrainingBook(account_path)
        self.side = ctk.StringVar(self, "Купить VC")
        self.mode = ctk.StringVar(self, "Рынок")
        self.price = ctk.StringVar(self, "1")
        self.quantity = ctk.StringVar(self, "1")
        self.levels = {}
        self.mine = []
        self.feedback = ctk.StringVar(self)
        self.total = ctk.StringVar(self)
        self.fee_info = ctk.StringVar(self)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 5))
        self.label(header, "VC / USDT", 26, "accent2").pack(side="left")
        mode = ctk.CTkSegmentedButton(header, values=["Рынок", "Учебный"],
                                      variable=self.mode, command=self.refresh,
                                      selected_color=p["panel2"], selected_hover_color=p["border"],
                                      unselected_color=p["panel"], unselected_hover_color=p["border"])
        mode.pack(side="right")
        self.status = self.label(self, "", 13, "dim")
        self.status.grid(row=1, column=0, sticky="w", padx=22, pady=(0, 7))

        self.tabs = ctk.CTkTabview(self, fg_color=p["panel"], height=150,
                                   segmented_button_selected_color=p["border"],
                                   segmented_button_unselected_color=p["panel2"])
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=18)
        book = self.tabs.add("Стакан")
        own = self.tabs.add("Мои заявки")
        account = self.tabs.add("Баланс")
        self.available_label = self.label(account, "", 16, "accent2")
        self.available_label.pack(anchor="w", padx=12, pady=(16, 8))
        self.held_label = self.label(account, "", 14, "dim")
        self.held_label.pack(anchor="w", padx=12)
        book.grid_columnconfigure((0, 1), weight=1, uniform="side")
        book.grid_rowconfigure(0, weight=1)
        style = ttk.Style(self)
        # Custom element layout avoids platform theme backgrounds overriding wallet colors.
        style.layout("VCBook.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("VCBook.Treeview", background=p["panel"], fieldbackground=p["panel"],
                        foreground="#f2edf5", font=("Consolas", 11), rowheight=27, borderwidth=0)
        style.map("VCBook.Treeview", background=[("selected", p["border"])],
                  foreground=[("selected", "#ffffff")])
        self.trees = {}
        self.empties = {}
        for col, (side, title, tint) in enumerate((("buy", "Покупают VC", "green"),
                                                   ("sell", "Продают VC", "red"))):
            panel = ctk.CTkFrame(book, fg_color=p["panel"])
            panel.grid(row=0, column=col, sticky="nsew", padx=6)
            self.label(panel, title, 16, tint).pack(anchor="w")
            captions = ctk.CTkFrame(panel, fg_color=p["panel2"], corner_radius=6)
            captions.pack(fill="x", pady=(5, 1))
            self.label(captions, "Цена, USDT", 12, "dim").pack(side="left", padx=8)
            self.label(captions, "Объём, VC", 12, "dim").pack(side="right", padx=15)
            tree, body = self.table(panel, ("price", "depth", "qty"))
            tree.tag_configure("level", foreground=p[tint])
            tree.bind("<<TreeviewSelect>>", lambda _, s=side: self.pick(s))
            self.trees[side] = tree
            self.empties[side] = self.label(body, "", 13, "dim")
        self.cancel = ctk.CTkButton(own, text="Отменить выбранную", command=self.cancel_order,
                                    fg_color=p["panel2"], hover_color=p["border"])
        self.cancel.pack(side="bottom", anchor="e", pady=4)
        self.own_tree, own_body = self.table(own, ("side", "price", "remaining"))
        self.own_empty = self.label(own_body, "Открытых заявок нет", 13, "dim")
        self.own_tree.bind("<<TreeviewSelect>>", lambda _: self.cancel.configure(
            state="normal" if self.own_tree.selection() and self.is_demo else "disabled"))

        ticket = ctk.CTkFrame(self, fg_color=p["panel"], corner_radius=14)
        ticket.grid(row=3, column=0, sticky="ew", padx=18, pady=(9, 12))
        row = ctk.CTkFrame(ticket, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkSegmentedButton(row, values=["Купить VC", "Продать VC"], variable=self.side,
            selected_color=p["border"], unselected_color=p["panel2"],
            command=self.quote).pack(side="left")
        for label, variable in (("Цена, USDT", self.price), ("Объём, VC", self.quantity)):
            field = ctk.CTkFrame(row, fg_color="transparent")
            field.pack(side="left", padx=(12, 0))
            self.label(field, label, 11, "dim").pack(anchor="w")
            ctk.CTkEntry(field, width=92, textvariable=variable, fg_color=p["panel2"],
                         border_color=p["border"]).pack()
            variable.trace_add("write", self.quote)
        self.send = ctk.CTkButton(row, text="Выставить", width=104, command=self.submit,
                                  fg_color=p["accent"], hover_color=p["border"], text_color=p["bg"])
        self.send.pack(side="right", padx=3)
        self.label(ticket, "", 13, "accent2", self.total).pack(anchor="w", padx=14)
        self.label(ticket, "", 12, "dim", self.fee_info).pack(anchor="w", padx=14)
        self.label(ticket, "", 12, "dim", self.feedback).pack(anchor="w", padx=14, pady=(0, 5))
        self.refresh()

    @property
    def is_demo(self):
        return self.mode.get() == "Учебный"

    def label(self, parent, text, size, color, variable=None):
        return ctk.CTkLabel(parent, text=text, textvariable=variable, text_color=self.colors[color],
                            height=20, font=("Segoe UI", size, "bold" if size >= 16 else "normal"))

    def table(self, parent, columns):
        body = tk.Frame(parent, bg=self.colors["panel"])
        body.pack(fill="both", expand=True)
        tree = ttk.Treeview(body, columns=columns, show="", height=3,
                            selectmode="browse", style="VCBook.Treeview")
        bar = ctk.CTkScrollbar(body, command=tree.yview, width=10,
                               button_color=self.colors["border"], button_hover_color=self.colors["dim"])
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        for i, col in enumerate(columns):
            tree.column(col, width=80, minwidth=40, anchor="w" if i == 0 else "e")
        return tree, body

    def refresh(self, *_):
        demo = self.is_demo
        self.status.configure(text="Учебные заявки · средства кошелька не используются" if demo
                              else "Торговый сервис не подключён")
        held_vc, held_units = self.training.reserved()
        self.available_label.configure(text=(
            f"Доступно    {self.training.balance_vc - held_vc} VC    ·    "
            f"{price_text(usdt(self.training.balance_units - held_units))} USDT" if demo
            else "Торговый сервис не подключён"))
        self.held_label.configure(text=(
            f"В заявках    {held_vc} VC    ·    {price_text(usdt(held_units))} USDT" if demo else ""))
        for side, tree in self.trees.items():
            tree.delete(*tree.get_children())
            levels = self.training.levels(side) if demo else []
            self.levels[side] = levels
            peak = max((q for _, q in levels), default=1)
            for i, (price, volume) in enumerate(levels):
                tree.insert("", "end", iid=str(i), values=(price_text(price), "━" * max(1, round(7 * volume / peak)), volume),
                            tags=("level",))
            empty = self.empties[side]
            empty.place_forget()
            if not levels:
                empty.configure(text=("Пока нет покупателей" if side == "buy" else "Пока нет продавцов")
                                if demo else "Нет данных")
                empty.place(relx=.47, rely=.44, anchor="center")
        self.own_tree.delete(*self.own_tree.get_children())
        self.mine = [o for o in self.training.orders if o[3]] if demo else []
        for i, (side, price, qty, _) in enumerate(self.mine):
            self.own_tree.insert("", "end", iid=str(i), values=(
                "Покупка" if side == "buy" else "Продажа", price_text(price) + " USDT", f"{qty} VC"))
        self.own_empty.place_forget()
        if not self.mine:
            self.own_empty.place(relx=.5, rely=.45, anchor="center")
        self.cancel.configure(state="disabled")
        self.feedback.set("Минимальная цена · 1 USDT за VC")
        self.quote()

    def pick(self, side):
        sel = self.trees[side].selection()
        if sel and self.is_demo:
            p, q = self.levels[side][int(sel[0])]
            self.side.set("Продать VC" if side == "buy" else "Купить VC")
            self.price.set(price_text(p))
            self.quantity.set(str(q))

    def values(self):
        raw = self.price.get().strip().replace(",", ".")
        qty = self.quantity.get().strip()
        if not re.fullmatch(r"[0-9]{1,10}(\.[0-9]{1,6})?", raw) or Decimal(raw) < 1:
            raise ValueError("Введите цену от 1 USDT, до 6 знаков после запятой")
        if not re.fullmatch(r"[0-9]{1,10}", qty) or int(qty) < 1:
            raise ValueError("Введите целое количество VC больше нуля")
        return Decimal(raw), int(qty)

    def quote(self, *_):
        try:
            price, qty = self.values()
            limit = Settlement(quote_units(price, qty))
            buying = self.side.get() == "Купить VC"
            amount = limit.buyer_units if buying else limit.seller_units
            label = "Покупатель заплатит до" if buying else "Продавец получит от"
            self.total.set(f"{label} {price_text(usdt(amount))} USDT при полном исполнении")
            rate = price_text(Decimal(CREATOR_FEE_BPS) / 100)
            self.fee_info.set(f"Комиссия создателя {rate}% с покупателя · "
                              f"по лимитной цене {price_text(usdt(limit.creator_units))} USDT")
            enabled = self.is_demo
        except ValueError as error:
            self.total.set(str(error))
            self.fee_info.set("")
            enabled = False
        self.send.configure(state="normal" if enabled else "disabled")

    def submit(self):
        if not self.is_demo:
            return
        try:
            price, qty = self.values()
            filled, settled = self.training.submit("buy" if self.side.get() == "Купить VC" else "sell", price, qty)
        except ValueError as error:
            self.refresh()
            self.feedback.set(str(error))
            return
        self.refresh()
        self.feedback.set(f"Исполнено {filled} VC · остаток {qty - filled} VC · "
                          f"комиссия за исполнение {price_text(usdt(settled.creator_units))} USDT")

    def cancel_order(self):
        sel = self.own_tree.selection()
        if self.is_demo and sel:
            try:
                self.training.cancel(self.mine[int(sel[0])])
            except ValueError as error:
                self.refresh()
                self.feedback.set(str(error))
                return
            self.refresh()
            self.feedback.set("Остаток учебной заявки отменён")

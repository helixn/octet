"""VC/USDT order book. The training book exists only while its window is open."""
from decimal import Decimal
import re
import tkinter as tk
from tkinter import ttk

import customtkinter as ctk


def price_text(price):
    whole, _, fraction = format(price, "f").partition(".")
    return whole + "," + fraction.rstrip("0").ljust(2, "0")


class TrainingBook:
    def __init__(self):
        # Synthetic liquidity is visible only after the user selects training.
        self.orders = []
        for i in range(32):
            for side, cents in (("buy", 140 - i), ("sell", 144 + i)):
                self.orders.append([side, Decimal(cents) / 100, 8 + (i * 13 + cents) % 70, False])

    def levels(self, side):
        sizes = {}
        for direction, price, count, _ in self.orders:
            if side == direction:
                sizes[price] = sizes.get(price, 0) + count
        return sorted(sizes.items(), reverse=side == "buy")

    def submit(self, side, price, count):
        """Fill against resting prices, FIFO within a level. Keep an unfilled remainder."""
        remaining = count
        fills = []
        for order in sorted(self.orders, key=lambda x: x[1], reverse=side == "sell"):
            direction, limit, volume, own = order
            if direction == side or (limit > price if side == "buy" else limit < price):
                continue
            if own:
                raise ValueError("Сначала отмените встречную учебную заявку.")
            fill = min(remaining, volume)
            fills.append((order, fill))
            remaining -= fill
            if remaining == 0:
                break
        for order, fill in fills:
            order[2] -= fill
        self.orders = [o for o in self.orders if o[2]]
        if remaining:
            self.orders.append([side, price, remaining, True])
        return count - remaining


class MarketWindow(ctk.CTkToplevel):
    def __init__(self, parent, palette):
        super().__init__(parent)
        self.title("Vice City · Обмен VC/USDT")
        self.configure(fg_color=palette["bg"])
        self.transient(parent)
        self.geometry("760x590")
        self.minsize(630, 510)
        self.colors = p = palette
        self.training = TrainingBook()
        self.side = ctk.StringVar(self, "Купить VC")
        self.mode = ctk.StringVar(self, "Рынок")
        self.price = ctk.StringVar(self, "1")
        self.quantity = ctk.StringVar(self, "1")
        self.levels = {}
        self.mine = []
        self.feedback = ctk.StringVar(self)
        self.total = ctk.StringVar(self)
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
            self.total.set(f"Сумма по лимитной цене   {price_text(price * qty)} USDT")
            enabled = self.is_demo
        except ValueError as error:
            self.total.set(str(error))
            enabled = False
        self.send.configure(state="normal" if enabled else "disabled")

    def submit(self):
        if not self.is_demo:
            return
        try:
            price, qty = self.values()
            filled = self.training.submit("buy" if self.side.get() == "Купить VC" else "sell", price, qty)
        except ValueError as error:
            self.feedback.set(str(error))
            return
        self.refresh()
        self.feedback.set(f"Учебная заявка · исполнено {filled} VC · в стакане {qty - filled} VC")

    def cancel_order(self):
        sel = self.own_tree.selection()
        if self.is_demo and sel:
            self.training.orders.remove(self.mine[int(sel[0])])
            self.refresh()
            self.feedback.set("Остаток учебной заявки отменён")

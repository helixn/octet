"""Presentation widgets for the desktop wallet. All artwork is local."""
import math
import time
import tkinter as tk

import customtkinter as ctk
from PIL import Image, ImageColor, ImageDraw, ImageOps, ImageTk


def blend(a, b, amount):
    colors = zip(ImageColor.getrgb(a), ImageColor.getrgb(b))
    return "#" + "".join(f"{round(x + (y-x)*amount):02x}" for x, y in colors)


def glyph(name, color, size=20):
    """Small line icons share a 24-unit grid and a consistent optical weight."""
    image = Image.new("RGBA", (96, 96))
    d = ImageDraw.Draw(image)

    def line(*points):
        d.line([(x*4, y*4) for x, y in points], fill=color, width=7, joint="curve")

    def box(bounds, radius=2):
        d.rounded_rectangle(tuple(v*4 for v in bounds), radius=radius*4,
                            outline=color, width=7)

    if name == "wallet":
        box((2, 5, 22, 20), 3)
        box((15, 10, 22, 15), 1)
        line((4, 5), (15, 2), (17, 5))
    elif name == "mining":
        line((3, 20), (3, 13), (7, 13), (7, 20))
        line((10, 20), (10, 9), (14, 9), (14, 20))
        line((17, 20), (17, 4), (21, 4), (21, 20))
    elif name == "node":
        for y in (3, 13):
            box((3, y, 21, y+8))
            line((6, y+4), (8, y+4))
    elif name == "pool":
        line((12, 7), (12, 12), (5, 12), (5, 17))
        line((12, 12), (19, 12), (19, 17))
        for x, y in ((12, 5), (5, 19), (19, 19)):
            box((x-3, y-2, x+3, y+2), 1)
    elif name == "appearance":
        for y, x in ((5, 9), (12, 16), (19, 7)):
            line((2, y), (x-2, y))
            line((x+2, y), (22, y))
            box((x-2, y-2, x+2, y+2), 1)
    elif name == "about":
        box((2, 2, 22, 22), 10)
        line((12, 10), (12, 17))
        line((12, 6), (12, 8))
    elif name == "copy":
        box((8, 8, 21, 21))
        line((5, 17), (3, 17), (3, 3), (17, 3), (17, 5))
    elif name == "brand":
        for pts, shade in [
            ([(1, 7), (9, 1), (18, 1), (10, 7)], "#FFAD76"),
            ([(1, 7), (10, 7), (6, 17), (1, 17)], "#FF7950"),
            ([(1, 17), (6, 17), (14, 17), (20, 23), (8, 23)], "#FF3D9A"),
            ([(14, 17), (19, 6), (23, 6), (23, 15), (20, 23)], "#AD76FF"),
            ([(10, 7), (18, 1), (23, 6), (19, 6), (14, 10)], "#FFD9AC"),
        ]:
            d.polygon([(x*4, y*4) for x, y in pts], fill=shade)
    return ctk.CTkImage(image, size=(size, size))


class Panorama(tk.Canvas):
    """A cover that crops with the window and keeps its typography legible."""

    def __init__(self, parent, source, tint, background):
        super().__init__(parent, height=190, highlightthickness=0, bd=0,
                         background=background)
        self.source = source
        self.tint = tint
        self.background = background
        self.bind("<Configure>", self._paint)

    def _paint(self, event):
        w, h = event.width, event.height
        if min(w, h) < 4:
            return
        cover = ImageOps.fit(self.source, (w, h), centering=(.5, .34))
        shadow = Image.new("L", (256, 1))
        shadow.putdata([round(235*(1-x/255)**2.2 + 14) for x in range(256)])
        cover.paste(self.tint, (0, 0, w, h), shadow.resize((w, h)))
        # Round off the image itself, so the corners match the page beneath.
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, w-1, h-1), radius=15, fill=255)
        panel = Image.new("RGB", (w, h), self.background)
        panel.paste(cover, mask=mask)
        self.photo = ImageTk.PhotoImage(panel, master=self)
        self.delete("all")
        self.create_image(0, 0, image=self.photo, anchor="nw")
        x = round(h * .17)
        self.create_text(x+3, h*.24, anchor="w", text="T H E   P A R A D I S E   C O I N",
                         fill="#FFDBBF", font=("Segoe UI Semibold", -max(10, round(h*.057))))
        self.create_text(x, h*.51, anchor="w", text="Vice City",
                         fill="#FFF3E9", font=("Brush Script MT", -round(h*.45), "italic"))
        self.create_line(x+4, h*.81, x+27, h*.81, fill="#FF806F", width=2)
        self.create_text(x+38, h*.81, anchor="w", text="OctetHash   /   ML-DSA-65",
                         fill="#FFF2F7", font=("Consolas", -max(11, round(h*.067))))


class CoastIntro(tk.Canvas):
    """Play on the main window. Skip and completion share one reveal path."""

    def __init__(self, root, film_path, enabled):
        super().__init__(root, highlightthickness=0, bd=0, background="#100C24")
        self.root = root
        self.ready = None
        self.skipped = not enabled
        self.film = None
        if enabled:
            try:
                self.film = Image.open(film_path)
                self.frame_count = self.film.n_frames
            except (OSError, ValueError):
                self.skipped = True
        self.place(x=0, y=0, relwidth=1, relheight=1)
        self.started = time.monotonic()
        self.tick_id = None
        self.photo = None
        self.frame_key = None
        self.bind("<ButtonRelease-1>", self._click)
        self.bind("<Motion>", self._cursor)
        self.keys = {key: root.bind(key, self.skip, add="+")
                     for key in ("<Escape>", "<space>")}
        self.tick_id = self.after_idle(self._tick)

    def _in_skip(self, e):
        return e.x > self.winfo_width()-170 and e.y < 76

    def _click(self, e):
        if self._in_skip(e):
            self.skip()

    def _cursor(self, e):
        self.configure(cursor="hand2" if self._in_skip(e) else "")

    def skip(self, event=None):
        self.skipped = True
        if self.ready:
            self._finish()
        return "break"

    def _finish(self):
        callback = self.ready
        self.ready = None
        self.destroy()
        callback()

    def destroy(self):
        if self.tick_id:
            self.after_cancel(self.tick_id)
            self.tick_id = None
        for key, binding in self.keys.items():
            self.root.unbind(key, binding)
        if self.film:
            self.film.close()
        super().destroy()

    def _tick(self):
        self.tick_id = None
        elapsed = time.monotonic() - self.started
        w, h = self.winfo_width(), self.winfo_height()
        ended = self.skipped or elapsed >= 8
        if ended and self.ready:
            self._finish()
            return
        self.delete("caption")
        if w > 2 and h > 2 and self.film and not self.skipped:
            frame = min(int(elapsed * 24), self.frame_count-1)
            if self.frame_key != (frame, w, h):
                try:
                    self.film.seek(frame)
                    scene = ImageOps.fit(self.film.convert("RGB"), (w, h),
                                         method=Image.Resampling.BILINEAR)
                except (OSError, ValueError, EOFError):
                    self.skipped = True
                else:
                    self.photo = ImageTk.PhotoImage(scene, master=self)
                    self.delete("scene")
                    self.create_image(0, 0, image=self.photo, anchor="nw", tags="scene")
                    self.frame_key = (frame, w, h)
        if self.skipped:
            self.delete("scene")
        def title(x, y, words, size, color, anchor="center", family="Segoe UI", bold=False):
            self.create_text(x+1, y+1, text=words, anchor=anchor, fill="#26152C",
                             font=(family, -size, "bold" if bold else "normal"), tags="caption")
            self.create_text(x, y, text=words, anchor=anchor, fill=color,
                             font=(family, -size, "bold" if bold else "normal"), tags="caption")

        edge = max(24, round(w*.042))
        if self.skipped or elapsed >= 5.95:
            opacity = 1 if self.skipped else min(1., (elapsed-5.95)/.55)
            title(w/2, h*.49, "OCTET HQ", max(36, round(min(w/9, h/8))),
                  blend("#3E2449", "#FFF2E4", opacity), family="Segoe UI Black", bold=True)
            title(w/2, h*.60, "V I C E     C I T Y", 15,
                  blend("#3E2449", "#FFB78D", opacity), family="Consolas")
        if not self.skipped:
            self.create_rectangle(w-151, 23, w-23, 54, outline="#BEA4BE",
                                  fill="#25182E", tags="caption")
            title(w-87, 39, "Пропустить   Esc", 12, "#FFF0F6")
            chapter = ("Залив Бискейн" if elapsed < 2.22 else
                       "Саут-Бич" if elapsed < 4.46 else "Оушен-драйв")
            title(edge, h-56, chapter, 20, "#FFFAF5", anchor="w", bold=True)
            self.create_line(edge, h-30, w-edge, h-30, fill="#795568", width=2, tags="caption")
            self.create_line(edge, h-30, edge+(w-2*edge)*min(1., elapsed/8), h-30,
                             fill="#FFAA83", width=3, tags="caption")
        if ended:
            title(w/2, h*.73, "Открываем кошелёк…", 14, "#DDD1E2")
        # Slide the final frame off the dashboard, both in the same window.
        if elapsed > 7.65 and self.ready and not self.skipped:
            progress = min(1., (elapsed-7.65)/.35)
            self.place_configure(y=-round(h*progress**2))
        self.tick_id = self.after(max(8, round((math.floor(elapsed*24)+1)*1000/24
                                               - (time.monotonic()-self.started)*1000)), self._tick)

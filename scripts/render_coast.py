"""Bake the launch film from the three supplied coastal reference plates.

python scripts/render_coast.py skyline.jpg beach.jpg boulevard.jpg output.webp
Requires Pillow and ffmpeg only on the machine producing the film.
"""
import math
from pathlib import Path
import subprocess
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter


WIDTH, HEIGHT, FPS = 1120, 630, 24
ASPECT = WIDTH / HEIGHT


def clamp(n):
    return min(1., max(0., n))


class CoastShot:
    """Project a photograph onto a relief surface and move a perspective camera."""

    def __init__(self, path, scene):
        self.scene = scene
        with Image.open(path) as original:
            self.plate = original.convert("RGB")
        self.width, self.height = self.plate.size
        # A low-frequency emissive pass highlights the windows and water.
        emission = self.plate.point(lambda c: max(0, (c - 152) * 2))
        self.bloom = emission.filter(ImageFilter.GaussianBlur(10))
        self.depth = self.depth_map()
        self.grid = [(x, y, min(x + 32, WIDTH), min(y + 30, HEIGHT))
                     for y in range(0, HEIGHT, 30) for x in range(0, WIDTH, 32)]

    def depth_map(self):
        # Inverse depth. Water and the boulevard recede to their respective
        # vanishing points; nearby palms and facades rise out of those planes.
        size = 192
        field = Image.new("L", (size, size))
        pixels = field.load()
        for j in range(size):
            v = j / (size - 1)
            for i in range(size):
                u = i / (size - 1)
                if self.scene == "bay":
                    depth = .045 + .89 * clamp((v - .75) / .25)
                elif self.scene == "beach":
                    depth = max(.04, (v - .595) * 2.4, (u - .33) * .86)
                else:
                    depth = max(.05, (v - .42) * 1.48,
                                (u - .43) * 1.30, (.42 - u) * 1.30)
                pixels[i, j] = int(255 * clamp(depth))
        d = ImageDraw.Draw(field)
        if self.scene == "bay":
            d.polygon([(0, 0), (43, 0), (52, 19), (38, 32), (53, 56),
                       (29, 38), (0, 180)], fill=138)
        return field.filter(ImageFilter.GaussianBlur(3))

    def frame(self, t, seconds):
        # Camera positions are in camera-space units at the nearest depth.
        # Each shot travels continuously through its dissolve handles.
        if self.scene == "bay":
            cx, cy, cz = -.06 + .12*t, -.04*t, .04 + .20*t
            yaw, pitch, zoom, center = -.035 + .065*t, -.012 + .025*t, .77, .58
        elif self.scene == "beach":
            cx, cy, cz = .10 - .17*t, -.105*t, .02 + .24*t
            yaw, pitch, zoom, center = -.06 + .085*t, .06 - .085*t, .86, .54
        else:
            cx, cy, cz = -.05 + .115*t, -.055*t, .015 + .26*t
            yaw, pitch, zoom, center = -.04 + .065*t, .035 - .045*t, .79, .515
        cos_y, sin_y = math.cos(yaw), math.sin(yaw)
        cos_p, sin_p = math.cos(pitch), math.sin(pitch)
        pixels = self.depth.load()
        scale_y = self.width / self.height / ASPECT
        points = {}

        def project(x, y):
            if (x, y) in points:
                return points[x, y]
            rx = (x / WIDTH - .5) * zoom
            ry = (.5 - y / HEIGHT) * zoom / ASPECT
            # Rotate the ray, then intersect with the source camera's relief
            # mesh. A second lookup resolves parallax at building silhouettes.
            rz = cos_p - ry * sin_p
            ray_x = (cos_y * rx + sin_y * rz) / (cos_y * rz - sin_y * rx)
            ray_y = (cos_p * ry + sin_p) / (cos_y * rz - sin_y * rx)
            u, v = .5 + ray_x, center - ray_y * ASPECT * scale_y
            for _ in range(2):
                inv_z = pixels[round(clamp(u)*191), round(clamp(v)*191)] / 255
                travel = 1 - cz * inv_z
                u = .5 + ray_x * travel + cx * inv_z
                v = center - (ray_y * travel + cy * inv_z) * ASPECT * scale_y
            water = 0.
            if self.scene == "bay":
                water = clamp((v - .76)*5)
            elif self.scene == "beach":
                water = clamp((v - .61 - .10*u)*5)
            v += water * .0018 * math.sin(v*95 + seconds*3.6 + u*8)
            u += water * .0013 * math.sin(v*118 - seconds*2.2)
            points[x, y] = (u*self.width, v*self.height)
            return points[x, y]

        mesh = []
        for left, top, right, bottom in self.grid:
            quad = (project(left, top) + project(left, bottom)
                    + project(right, bottom) + project(right, top))
            mesh.append(((left, top, right, bottom), quad))
        glow = .15 + .045 * math.sin(seconds * 2.6)
        lit = ImageChops.screen(self.plate, self.bloom.point(lambda c: c*glow))
        return lit.transform((WIDTH, HEIGHT), Image.Transform.MESH, mesh,
                             Image.Resampling.BICUBIC)


def render(skyline, beach, boulevard, output):
    shots = [CoastShot(p, label) for p, label in
             zip((skyline, beach, boulevard), ("bay", "beach", "drive"))]
    intervals = [(0, 2.45), (2.03, 4.65), (4.25, 8.)]
    encoder = subprocess.Popen([
        "ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt",
        "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-",
        "-an", "-c:v", "libwebp_anim", "-quality", "76", "-compression_level",
        "3", "-loop", "0", str(output)], stdin=subprocess.PIPE)
    try:
        for frame in range(8*FPS):
            sec = frame / FPS
            current = None
            for i, (begin, end) in enumerate(intervals):
                if begin <= sec < end:
                    scene = shots[i].frame((sec-begin)/(end-begin), sec)
                    if current is not None:
                        fraction = clamp((sec-begin)/(intervals[i-1][1]-begin))
                        scene = Image.blend(current, scene, fraction*fraction*(3-2*fraction))
                    current = scene
            light = min(1., .06 + sec/.55) * (1 - .66*clamp((sec-5.9)/.8))
            encoder.stdin.write(current.point(lambda c: c*light).tobytes())
    finally:
        encoder.stdin.close()
    if encoder.wait():
        raise RuntimeError("ffmpeg could not encode the launch film")


if __name__ == "__main__":
    render(*(Path(arg) for arg in sys.argv[1:]))

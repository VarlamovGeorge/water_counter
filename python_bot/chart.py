"""Monthly changes of the two cumulative counters, in Moscow wall time."""
from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
import sqlite3

from PIL import Image, ImageDraw, ImageFont

if __package__:
    from .readings import _latest
else:
    from readings import _latest


MONTHS = "Янв Фев Мар Апр Май Июн Июл Авг Сен Окт Ноя Дек".split()
INK, MUTED, BLUE, ORANGE = "#132D44", "#506880", "#086AB8", "#C44821"


def monthly(db_path, now):
    """Use the last reading before each month as its opening balance."""
    months = []
    for offset in range(11, -1, -1):
        year, month = divmod(now.year * 12 + now.month - 1 - offset, 12)
        months.append(datetime(year, month + 1, 1))
    result = []
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        before = timedelta(milliseconds=1)
        previous = [_latest(db, k, months[0] - before) for k in (1, 2)]
        for i, start in enumerate(months):
            end = months[i+1] - before if i < 11 else now
            values = []
            for k, last in enumerate(previous, 1):
                current = _latest(db, k, end)
                valid = (current and last and current.date >= start
                         and start - last.date <= timedelta(days=1))
                values.append(current.value - last.value if valid else None)
                previous[k-1] = current
            # The October–December backfill uses negative IDs.
            estimate = db.execute(
                "SELECT 1 FROM WATER WHERE ID < 0 AND DATE BETWEEN ? AND ? LIMIT 1",
                (start.isoformat(timespec="milliseconds")+"Z", end.isoformat(timespec="milliseconds")+"Z")
            ).fetchone()
            result.append((start, *values, bool(estimate)))
    return result


def _font(size, bold=False):
    for name in (("DejaVuSans-Bold.ttf", "arialbd.ttf") if bold else ("DejaVuSans.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    raise OSError("Install DejaVu Sans or Arial with Cyrillic support")


def annual_chart(db_path, now):
    rows = monthly(db_path, now)
    numbers = [v for _, cold, hot, _ in rows for v in (cold, hot) if v is not None]
    low, high = min([0] + numbers), max([1] + numbers)
    image = Image.new("RGB", (1080, 1440), "#FFFFFF")
    draw = ImageDraw.Draw(image)
    title, body, label, small = _font(55, True), _font(32, True), _font(30), _font(26)
    draw.text((48, 36), "Расход воды", font=title, fill=INK)
    draw.text((1032, 70), "м³", font=title, fill=INK, anchor="rm")
    draw.text((50, 124), f"12 месяцев   /   по {now:%d.%m.%Y}   /   Москва", font=label, fill=MUTED)
    for x, name, color in [(50, "Месяц", MUTED), (731, "Холодная", BLUE), (898, "Горячая", ORANGE)]:
        draw.text((x, 196), name, font=small, fill=color)
    scale = 455 / (high - low)
    zero = 236 - round(low * scale)
    for i, (start, cold, hot, estimate) in enumerate(rows):
        y = 282 + 86 * i
        rect = (30, y-42, 1050, y+42)
        if i == 11 or i % 2 == 0:
            draw.rounded_rectangle(rect, radius=12, fill="#E9F1F8" if i == 11 else "#F5F8FB")
        name = f"{MONTHS[start.month-1]} {start:%y}" + (" *" if estimate else "")
        draw.text((50, y), name, font=label, fill=INK, anchor="lm")
        draw.line((zero, y-29, zero, y+29), fill="#B5C7D5", width=2)
        for value, dy, x, color in [(cold, -14, 869, BLUE), (hot, 14, 1024, ORANGE)]:
            if value:
                edge = zero + round(value * scale)
                draw.rounded_rectangle((min(zero, edge), y+dy-10, max(zero, edge), y+dy+10),
                                       radius=4, fill=color)
            text = "—" if value is None else f"{value/1000:.3f}".replace(".", ",")
            draw.text((x, y), text, font=body, fill=color, anchor="rm")
    draw.text((50, 1308), "Текущий месяц ещё не завершён. Прочерк — нет данных.",
              font=small, fill=MUTED)
    if any(row[-1] for row in rows):
        draw.text((50, 1356), "* Часть показаний рассчитана по соседним измерениям.",
                  font=small, fill=MUTED)
    result = BytesIO()
    result.name = "water-12-months.png"
    image.save(result, "PNG")
    result.seek(0)
    return result

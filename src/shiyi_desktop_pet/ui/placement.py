"""Work-area placement in Qt global logical coordinates, including negative origins."""

from PySide6.QtCore import QPoint, QRect, QSize


def _area(rect: QRect) -> int:
    return 0 if rect.isEmpty() else rect.width() * rect.height()


def work_area_for(body: QRect, point: QPoint, areas: list[QRect]) -> QRect:
    available = [area for area in areas if not area.isEmpty()]
    if not available:
        raise ValueError("no available screen geometry")
    for area in available:
        if area.contains(point):
            return QRect(area)

    def proximity(area):
        x = max(area.left() - point.x(), 0, point.x() - area.right())
        y = max(area.top() - point.y(), 0, point.y() - area.bottom())
        return _area(area.intersected(body)), -(x*x + y*y)

    return QRect(max(available, key=proximity))


def place_popover_near_pet(
    body: QRect, point: QPoint, size: QSize, areas: list[QRect], *, minimum_size: QSize | None = None,
) -> QRect:
    screen = work_area_for(body, point, areas)
    margin = min(6, (screen.width() - 1) // 2, (screen.height() - 1) // 2)
    work = screen.adjusted(margin, margin, -margin, -margin)
    requested = size.expandedTo(minimum_size) if minimum_size is not None else size
    width, height = min(work.width(), requested.width()), min(work.height(), requested.height())
    min_width = min(width, minimum_size.width() if minimum_size is not None else 240)
    min_height = min(height, minimum_size.height() if minimum_size is not None else 110)

    def fit(x, y):
        return QRect(max(work.left(), min(x, work.right() - width + 1)),
                     max(work.top(), min(y, work.bottom() - height + 1)), width, height)

    gap = 8
    y = point.y() - min(54, height // 3)
    sides = [fit(body.right() + gap + 1, y), fit(body.left() - gap - width, y)]
    if point.x() < body.center().x():
        sides.reverse()
    x = point.x() - width // 2
    options = [*sides, fit(x, body.bottom() + gap + 1), fit(x, body.top() - gap - height)]
    face = QRect(body.x(), body.y(), body.width(), max(1, body.height() // 2))
    best = min(options, key=lambda r: (_area(r.intersected(face)), _area(r.intersected(body))))
    if not best.intersects(face):
        return best

    # In a short work area a full-height panel may cover the head on every
    # side. Give the scroll viewport the remaining strip below or above it.
    for obstacle in (body, face):
        slots = [
            work.adjusted(0, max(0, obstacle.bottom()+gap+1-work.top()), 0, 0),
            work.adjusted(0, 0, 0, min(0, obstacle.top()-gap-1-work.bottom())),
            work.adjusted(max(0, obstacle.right()+gap+1-work.left()), 0, 0, 0),
            work.adjusted(0, 0, min(0, obstacle.left()-gap-1-work.right()), 0),
        ]
        candidates = []
        for slot in slots:
            w, h = min(width, slot.width()), min(height, slot.height())
            if w >= min_width and h >= min_height:
                candidates.append(QRect(max(slot.left(), min(x, slot.right()-w+1)),
                                        max(slot.top(), min(y, slot.bottom()-h+1)), w, h))
        if candidates:
            return max(candidates, key=_area)
    return best

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from livestream_frame_text_scan import (
    FrameReading,
    SCOREBOARD_STATE_BLANK,
    SCOREBOARD_STATE_VISIBLE,
)

_VISION_IMPORT_ERROR = None

try:
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError as exc:  # pragma: no cover - validated before worker scans run.
    cv2 = None
    np = None
    Image = None
    ImageDraw = None
    ImageFont = None
    ImageOps = None
    _VISION_IMPORT_ERROR = exc


SUPPORTED_SCORE_ENGINES = ("none", "fixed_digit")
SUPPORTED_NAME_ENGINES = ("none", "tesseract", "paddle")
SCORE_TEMPLATE_SIZE = (24, 36)
TIMER_TEMPLATE_SIZE = (28, 48)
SCORE_FIVE_SIX_SIMILARITY_MARGIN = 0.02
SCORE_THREE_EIGHT_SIMILARITY_MARGIN = 0.02
SCORE_THREE_MAX_BOTTOM_LEFT_DENSITY = 0.80
SCORE_ZERO_HOLE_MIN_CENTER_Y = 0.38
SCORE_ZERO_HOLE_MAX_CENTER_Y = 0.60
SCORE_MIN_WHITE_MIX = 0.28
SCORE_WHITE_MIX_OTSU_MARGIN = 0.07
SCORE_ROLE_MAX_DISTANCE = 45.0
SCORE_WHITE_MIX_MAX_RESIDUAL = 55.0
# Retain the corpus's narrowest valid 12x28 cells while rejecting stacked rows.
SCORE_CELL_MAX_HEIGHT_WIDTH_RATIO = 7 / 3
SCORE_BACKGROUND_PALETTES = (
    {
        "green": (49, 226, 81),
        "yellow": (243, 183, 25),
        "red": (199, 34, 54),
    },
    {
        "green": (38, 143, 45),
        "yellow": (158, 175, 33),
        "red": (171, 30, 49),
    },
)
OCR_FONT_DIR = Path(__file__).resolve().parent / "ocr_fonts"
NAME_LINE_TOP_WITHIN_ROW_RATIO = 0.02
NAME_LINE_BOTTOM_WITHIN_ROW_RATIO = 0.42
NAME_EXPANDED_BOTTOM_WITHIN_ROW_RATIO = 0.65
NAME_OCR_SCALE = 3
PADDLE_ROW_NAME_RETRY_SCALE = 4
PADDLE_SCALED_RETRY_MAX_ROW_HEIGHT = 40


def _configure_paddle_runtime():
    os.environ.setdefault("FLAGS_use_mkldnn", "0")
    os.environ.setdefault("FLAGS_use_onednn", "0")
    os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    os.environ.setdefault("OMP_NUM_THREADS", "1")


class EmptyTextParser:
    def parse(self, frame_second: int, score_image, timer_image) -> FrameReading:
        return FrameReading(frame_second=frame_second, score_engine="none")

    def parse_score_timer(
        self, frame_second: int, score_image, timer_image
    ) -> FrameReading:
        return self.parse(frame_second, score_image, timer_image)


@dataclass(frozen=True)
class DigitTemplate:
    digit: int
    mask: int
    pixel_count: int
    source: str


@dataclass(frozen=True)
class DigitPrediction:
    digit: int | None
    similarity: float
    source: str


@dataclass(frozen=True)
class ScoreCellRegion:
    row: int
    column: int
    role: str
    bounds: tuple[int, int, int, int]
    region_mask: object
    background_rgb: tuple[int, int, int]


@dataclass(frozen=True)
class ScoreLayout:
    name: str
    cells: tuple[ScoreCellRegion, ...]

    @property
    def cell_boxes(self) -> tuple[tuple[int, int, int, int], ...]:
        return tuple(cell.bounds for cell in self.cells)

    @property
    def background_roles(self) -> tuple[str, ...]:
        return tuple(cell.role for cell in self.cells)


@dataclass(frozen=True)
class NameRegionLayout:
    column_box: tuple[int, int, int, int]
    line_boxes: tuple[
        tuple[int, int, int, int],
        tuple[int, int, int, int],
    ]
    expanded_row_boxes: tuple[
        tuple[int, int, int, int],
        tuple[int, int, int, int],
    ]
    row_boundary: float
    reference_row_height: int
    use_scaled_retry: bool


@dataclass(frozen=True)
class ScoreboardDigitReading:
    digits: tuple[int, int, int, int, int, int] | None
    predictions: tuple[DigitPrediction, ...]
    has_layout: bool
    layout: ScoreLayout | None = None


@dataclass(frozen=True)
class ScoreDigitMask:
    mask: object
    x: int
    width: int
    image_width: int
    y: int = 0
    height: int = 0
    image_height: int = 0


@dataclass(frozen=True)
class TimerLayout:
    state: str
    foreground: str
    digit_boxes: tuple[tuple[int, int, int, int], ...]
    display_box: tuple[int, int, int, int]
    reference_digit_height: int
    structural_confidence: float


@dataclass(frozen=True)
class TimerDigitReading:
    state: str | None
    value: str | None
    predictions: tuple[DigitPrediction, ...]
    layout: TimerLayout | None = None


@dataclass(frozen=True)
class PaddleTextItem:
    text: str
    confidence: float | None
    box: tuple[float, float, float, float] | None = None


def _require_fixed_digit_dependencies():
    if (
        cv2 is None
        or np is None
        or Image is None
        or ImageDraw is None
        or ImageFont is None
    ):
        message = "fixed_digit score engine requires opencv-python, numpy, and pillow"
        if _VISION_IMPORT_ERROR is not None:
            message = f"{message}; import error: {_VISION_IMPORT_ERROR}"
        raise RuntimeError(message)


def _score_role_masks_from_rgb(rgb):
    """Assign every scoreboard-colored pixel to one and only one role."""
    rgb_float = rgb.astype("float32")
    roles = ("green", "yellow", "red")
    distances = []
    for role in roles:
        palette_distances = [
            np.linalg.norm(
                rgb_float - np.asarray(palette[role], dtype="float32"), axis=2
            )
            for palette in SCORE_BACKGROUND_PALETTES
        ]
        distances.append(np.minimum.reduce(palette_distances))
    role_distances = np.stack(distances, axis=2)
    closest_role = np.argmin(role_distances, axis=2)
    closest_distance = np.min(role_distances, axis=2)
    return {
        role: (closest_role == role_index)
        & (closest_distance <= SCORE_ROLE_MAX_DISTANCE)
        for role_index, role in enumerate(roles)
    }


def _score_role_masks(image):
    return _score_role_masks_from_rgb(np.asarray(image.convert("RGB")))


def _close_score_role_mask(mask):
    """Close one-pixel JPEG seams without bridging normal inter-cell gaps."""
    kernel = np.ones((2, 2), dtype="uint8")
    return cv2.morphologyEx(mask.astype("uint8"), cv2.MORPH_CLOSE, kernel).astype(bool)


def _score_role_components(image, role: str, role_mask=None):
    if role_mask is None:
        role_mask = _score_role_masks(image)[role]
    mask = np.asarray(role_mask, dtype=bool)
    component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
        mask.astype("uint8"), 8
    )
    min_area = max(20, int(image.width * image.height * 0.003))
    parents = list(range(component_count))
    cluster_bounds = [
        (int(x), int(y), int(x + width), int(y + height))
        for x, y, width, height, _ in stats
    ]
    cluster_areas = [int(area) for _, _, _, _, area in stats]

    def find(component_index):
        while parents[component_index] != component_index:
            parents[component_index] = parents[parents[component_index]]
            component_index = parents[component_index]
        return component_index

    def union(first_index, second_index):
        first_root = find(first_index)
        second_root = find(second_index)
        if first_root != second_root:
            parents[second_root] = first_root
            first_bounds = cluster_bounds[first_root]
            second_bounds = cluster_bounds[second_root]
            cluster_bounds[first_root] = (
                min(first_bounds[0], second_bounds[0]),
                min(first_bounds[1], second_bounds[1]),
                max(first_bounds[2], second_bounds[2]),
                max(first_bounds[3], second_bounds[3]),
            )
            cluster_areas[first_root] += cluster_areas[second_root]

    # In a very narrow cell, a zero can leave two full-width background pieces
    # plus only a thin colored sliver inside the counter. Rejoin that bounded
    # three-piece pattern before the ordinary local-seam pass.
    split_cell_triples = []
    for indexes in combinations(range(1, component_count), 3):
        # Identify the thin counter by width: a lower side fringe can start
        # above the counter, so vertical ordering alone is not reliable.
        center_index = min(
            indexes,
            key=lambda index: cluster_bounds[index][2] - cluster_bounds[index][0],
        )
        top_index, bottom_index = sorted(
            (index for index in indexes if index != center_index),
            key=lambda index: cluster_bounds[index][1],
        )
        top = cluster_bounds[top_index]
        center = cluster_bounds[center_index]
        bottom = cluster_bounds[bottom_index]
        top_width = top[2] - top[0]
        center_width = center[2] - center[0]
        bottom_width = bottom[2] - bottom[0]
        outer_heights = (top[3] - top[1], bottom[3] - bottom[1])
        top_center_gap = center[1] - top[3]
        center_bottom_gap = bottom[1] - center[3]
        outer_overlap = max(0, min(top[2], bottom[2]) - max(top[0], bottom[0]))
        center_outer_overlap = max(
            0,
            min(top[2], center[2], bottom[2]) - max(top[0], center[0], bottom[0]),
        )
        total_height = bottom[3] - top[1]
        max_counter_gap = max(3, 0.50 * min(top_width, bottom_width))
        if (
            cluster_areas[center_index] < min_area
            and center_width <= 0.50 * min(top_width, bottom_width)
            and max(top_width, bottom_width) <= 1.35 * min(top_width, bottom_width)
            and max(outer_heights) <= 3 * min(outer_heights)
            and outer_overlap >= 0.80 * min(top_width, bottom_width)
            and center_outer_overlap >= 0.80 * center_width
            # Thin side fringes can extend alongside the counter for its full
            # height and overlap each other's vertical bounds on opposite
            # sides. Keep the counter between the outer pieces' midpoints;
            # the pixel checks below ensure overlap stays beside the counter.
            and (top[1] + top[3]) / 2 <= center[1]
            and center[3] <= (bottom[1] + bottom[3]) / 2
            and top_center_gap <= max_counter_gap
            and center_bottom_gap <= max_counter_gap
            and total_height <= 3.0 * max(top_width, bottom_width)
        ):
            # Overlap is allowed only beside the counter. A complete cell has
            # background below its own counter, and must not be joined to the
            # next row as though it were just the top fragment of one cell.
            counter_columns = slice(center[0], center[2])
            if np.any(labels[center[1] : top[3], counter_columns] == top_index):
                continue
            if np.any(labels[bottom[1] : center[3], counter_columns] == bottom_index):
                continue
            split_cell_triples.append((top_index, center_index, bottom_index))
    for top_index, center_index, bottom_index in split_cell_triples:
        union(top_index, center_index)
        union(top_index, bottom_index)

    # A white stroke or JPEG seam can split a cell's colored background into
    # nearby pieces. Small compression fragments can bridge the larger pieces,
    # so compare the accumulated cluster bounds and areas as pieces are joined.
    # A three-pixel seam is accepted only next to a tiny fragment. This handles
    # the colored sliver inside a zero spanning a very narrow cell without
    # closing the gap between full cell components in different rows.
    for first_index in range(1, component_count):
        for second_index in range(first_index + 1, component_count):
            first_root = find(first_index)
            second_root = find(second_index)
            if first_root == second_root:
                continue
            first_x, first_y, first_right, first_bottom = cluster_bounds[first_root]
            second_x, second_y, second_right, second_bottom = cluster_bounds[
                second_root
            ]
            first_width = first_right - first_x
            second_width = second_right - second_x
            horizontal_overlap = max(
                0,
                min(first_right, second_right) - max(first_x, second_x),
            )
            vertical_gap = max(
                0,
                first_y - second_bottom,
                second_y - first_bottom,
            )
            overlaps_smaller_span = horizontal_overlap >= 0.45 * min(
                first_width, second_width
            )
            shares_horizontal_span = horizontal_overlap >= 0.45 * max(
                first_width, second_width
            )
            has_small_fragment = (
                min(cluster_areas[first_root], cluster_areas[second_root]) < min_area
            )
            # A compressed diagonal can leave a fragment slightly above the
            # absolute noise threshold. Treat it as small relative to its
            # neighbor only when both still share a substantial horizontal span.
            has_small_fragment = has_small_fragment or (
                shares_horizontal_span
                and min(cluster_areas[first_root], cluster_areas[second_root])
                <= 0.40 * max(cluster_areas[first_root], cluster_areas[second_root])
            )
            combined_width = max(first_right, second_right) - min(first_x, second_x)
            combined_height = max(first_bottom, second_bottom) - min(first_y, second_y)
            aspect_width = combined_width if has_small_fragment else horizontal_overlap
            # A diagonal stroke (notably a 2) can split an unusually narrow
            # cell into two pieces whose vertical spans overlap. Use the same
            # 3:1 limit as the counter repair only for those overlapping pieces;
            # separated rows still need the stricter aspect check.
            max_aspect_ratio = (
                3.0
                if min(first_bottom, second_bottom) > max(first_y, second_y)
                else SCORE_CELL_MAX_HEIGHT_WIDTH_RATIO
            )
            has_plausible_cell_aspect = (
                combined_height <= max_aspect_ratio * aspect_width
            )
            if (
                vertical_gap <= 2
                and overlaps_smaller_span
                and (shares_horizontal_span or has_small_fragment)
                and has_plausible_cell_aspect
            ):
                union(first_index, second_index)

    clusters = {}
    for component_index in range(1, component_count):
        clusters.setdefault(find(component_index), []).append(component_index)
    min_height = max(8, int(image.height * 0.08))
    min_width = max(4, int(image.width * 0.015))
    rgb = np.asarray(image.convert("RGB"))
    components = []
    for component_indexes in clusters.values():
        component = np.isin(labels, component_indexes)
        component_y, component_x = np.where(component)
        x = int(component_x.min())
        y = int(component_y.min())
        # A one-scanline JPEG fringe can extend a cell into its neighbor even
        # though it is not part of the cell's stable horizontal span.
        column_support = np.bincount(component_x, minlength=image.width)
        supported_x = np.flatnonzero(column_support >= 2)
        if supported_x.size:
            x = int(supported_x.min())
            right = int(supported_x.max() + 1)
        else:
            right = int(component_x.max() + 1)
        width = right - x
        height = int(component_y.max() - y + 1)
        area = int(component.sum())
        if area < min_area or height < min_height or width < min_width:
            continue
        component_mask = component[y : y + height, x : x + width]
        component_mask = _close_score_role_mask(component_mask)
        if float(component_mask.mean()) < 0.25:
            continue
        points = np.column_stack(np.where(component_mask))[:, ::-1].astype("int32")
        if len(points) < 3:
            continue
        contour = cv2.convexHull(points)
        region_mask = np.zeros(component_mask.shape, dtype="uint8")
        cv2.drawContours(region_mask, [contour], -1, 1, cv2.FILLED)
        colored_pixels = rgb[y : y + height, x : x + width][component_mask]
        background_rgb = tuple(
            int(round(value)) for value in np.median(colored_pixels, axis=0)
        )
        components.append(
            ScoreCellRegion(
                row=-1,
                column=-1,
                role=role,
                bounds=(x, y, x + width, y + height),
                region_mask=region_mask.astype(bool),
                background_rgb=background_rgb,
            )
        )
    return tuple(components)


def _component_vertical_overlap(
    first: ScoreCellRegion, second: ScoreCellRegion
) -> float:
    first_box = first.bounds
    second_box = second.bounds
    overlap = max(
        0, min(first_box[3], second_box[3]) - max(first_box[1], second_box[1])
    )
    min_height = max(1, min(first_box[3] - first_box[1], second_box[3] - second_box[1]))
    return overlap / min_height


def _row_vertical_overlap(first, second) -> float:
    overlap = max(0, min(first[1], second[1]) - max(first[0], second[0]))
    min_height = max(1, min(first[1] - first[0], second[1] - second[0]))
    return overlap / min_height


def _score_row_candidates(role_components):
    rows = []
    for green in role_components["green"]:
        for yellow in role_components["yellow"]:
            for red in role_components["red"]:
                cells = (green, yellow, red)
                boxes = tuple(cell.bounds for cell in cells)
                if not (boxes[0][0] < boxes[1][0] < boxes[2][0]):
                    continue
                heights = tuple(box[3] - box[1] for box in boxes)
                if max(heights) > min(heights) * 1.35:
                    continue
                if (
                    min(
                        _component_vertical_overlap(first, second)
                        for first, second in combinations(cells, 2)
                    )
                    < 0.65
                ):
                    continue
                max_gap = max(6, int(np.median(heights) * 0.40))
                gaps = (boxes[1][0] - boxes[0][2], boxes[2][0] - boxes[1][2])
                if any(gap < -2 or gap > max_gap for gap in gaps):
                    continue
                row_top = min(box[1] for box in boxes)
                row_bottom = max(box[3] for box in boxes)
                score = sum(int(cell.region_mask.sum()) for cell in cells) - sum(
                    abs(gap) for gap in gaps
                )
                rows.append((row_top, row_bottom, cells, score))
    return tuple(rows)


def _detected_rendered_score_cells(image):
    role_masks = _score_role_masks(image)
    role_components = {
        role: _score_role_components(image, role, role_masks[role])
        for role in ("green", "yellow", "red")
    }
    rows = _score_row_candidates(role_components)
    if len(rows) < 2:
        # The stopped-state outline can leave thin red JPEG bridges between a
        # penalty cell and surrounding red chrome, especially after scaling.
        # Retry only failed layouts with those bridges opened; applying this to
        # ordinary narrow red cells would remove legitimate background pieces.
        opened_red_mask = cv2.morphologyEx(
            role_masks["red"].astype("uint8"),
            cv2.MORPH_OPEN,
            np.ones((3, 3), dtype="uint8"),
        ).astype(bool)
        opened_red_components = _score_role_components(image, "red", opened_red_mask)
        opened_role_components = {**role_components, "red": opened_red_components}
        opened_rows = _score_row_candidates(opened_role_components)
        if len(opened_rows) < 2:
            # A 3x3 opening can erase the thin background around a small zero.
            # Try a gentler opening, with complementary anchors to avoid the
            # one-pixel translation of OpenCV's default even-sized kernel.
            kernel = np.ones((2, 2), dtype="uint8")
            opened_red_mask = cv2.dilate(
                cv2.erode(role_masks["red"].astype("uint8"), kernel, anchor=(0, 0)),
                kernel,
                anchor=(1, 1),
            ).astype(bool)
            opened_red_components = _score_role_components(
                image, "red", opened_red_mask
            )
            opened_role_components = {**role_components, "red": opened_red_components}
            opened_rows = _score_row_candidates(opened_role_components)
        if len(opened_rows) >= 2:
            role_components = opened_role_components
            rows = opened_rows
    layouts = []
    for first_index, first in enumerate(rows):
        for second in rows[first_index + 1 :]:
            top, bottom = sorted((first, second), key=lambda item: item[0])
            if _row_vertical_overlap(top, bottom) > 0.10:
                continue
            row_height = np.median((top[1] - top[0], bottom[1] - bottom[0]))
            row_gap = bottom[0] - top[1]
            if row_gap < -row_height * 0.10 or row_gap > row_height * 0.65:
                continue
            max_position_delta = max(6, int(row_height * 0.35))
            if any(
                abs(top_cell.bounds[0] - bottom_cell.bounds[0]) > max_position_delta
                for top_cell, bottom_cell in zip(top[2], bottom[2])
            ):
                continue
            selected = top[2] + bottom[2]
            if len({id(cell) for cell in selected}) != 6:
                continue
            cells = tuple(
                ScoreCellRegion(
                    row=index // 3,
                    column=index % 3,
                    role=cell.role,
                    bounds=cell.bounds,
                    region_mask=cell.region_mask,
                    background_rgb=cell.background_rgb,
                )
                for index, cell in enumerate(selected)
            )
            layouts.append((top[3] + bottom[3], cells))
    if not layouts:
        return ()
    layouts.sort(key=lambda item: item[0], reverse=True)
    if len(layouts) > 1 and layouts[0][0] == layouts[1][0]:
        return ()
    return layouts[0][1]


class ScoreboardLocator:
    """Locate scoreboard cells from their rendered grid instead of crop ratios."""

    def locate_candidates(self, image) -> tuple[ScoreLayout, ...]:
        if image is None:
            return ()

        cells = _detected_rendered_score_cells(image)
        if len(cells) != 6:
            return ()
        return (ScoreLayout("detected_rendered", cells),)

    def locate(self, image) -> ScoreLayout | None:
        candidates = self.locate_candidates(image)
        return candidates[0] if candidates else None


def _name_regions_from_score_layout(
    image_size: tuple[int, int], layout: ScoreLayout
) -> NameRegionLayout:
    if len(layout.cells) != 6:
        raise ValueError("name region layout requires exactly six score cells")

    width, height = image_size
    if width <= 0 or height <= 0:
        raise ValueError("name region layout requires positive image dimensions")

    def clamp(value: int, lower: int, upper: int) -> int:
        return max(lower, min(upper, int(value)))

    row_spans = []
    for cells in (layout.cells[:3], layout.cells[3:]):
        row_top = clamp(min(cell.bounds[1] for cell in cells), 0, height - 1)
        row_bottom = clamp(max(cell.bounds[3] for cell in cells), row_top + 1, height)
        row_spans.append((row_top, row_bottom))

    grid_left = clamp(
        min(layout.cells[0].bounds[0], layout.cells[3].bounds[0]), 1, width
    )
    top_span, bottom_span = row_spans
    if top_span[1] < bottom_span[0]:
        row_boundary = (top_span[1] + bottom_span[0]) / 2
    else:
        top_center = (top_span[0] + top_span[1]) / 2
        bottom_center = (bottom_span[0] + bottom_span[1]) / 2
        row_boundary = (top_center + bottom_center) / 2

    line_boxes = []
    expanded_row_boxes = []
    for row_top, row_bottom in row_spans:
        row_height = row_bottom - row_top
        line_top = clamp(
            row_top + int(row_height * NAME_LINE_TOP_WITHIN_ROW_RATIO),
            row_top,
            row_bottom - 1,
        )
        line_bottom = clamp(
            row_top + int(row_height * NAME_LINE_BOTTOM_WITHIN_ROW_RATIO),
            line_top + 1,
            row_bottom,
        )
        expanded_bottom = clamp(
            row_top + int(row_height * NAME_EXPANDED_BOTTOM_WITHIN_ROW_RATIO),
            line_bottom,
            row_bottom,
        )
        line_boxes.append((0, line_top, grid_left, line_bottom))
        expanded_row_boxes.append((0, row_top, grid_left, expanded_bottom))

    reference_row_height = max(bottom - top for top, bottom in row_spans)
    column_top = top_span[0]
    column_bottom = clamp(bottom_span[1], column_top + 1, height)
    return NameRegionLayout(
        column_box=(0, column_top, grid_left, column_bottom),
        line_boxes=(line_boxes[0], line_boxes[1]),
        expanded_row_boxes=(expanded_row_boxes[0], expanded_row_boxes[1]),
        row_boundary=row_boundary,
        reference_row_height=reference_row_height,
        use_scaled_retry=(reference_row_height <= PADDLE_SCALED_RETRY_MAX_ROW_HEIGHT),
    )


def _score_digit_threshold(image, background_rgb=None, region_mask=None):
    rgb = np.asarray(image.convert("RGB"))
    if region_mask is None:
        region_mask = np.ones(rgb.shape[:2], dtype=bool)
    else:
        region_mask = np.asarray(region_mask, dtype=bool)
        if region_mask.shape != rgb.shape[:2]:
            raise ValueError("score cell region mask must match its image bounds")
    if background_rgb is not None:
        rgb_float = rgb.astype("float32")
        background = np.asarray(background_rgb, dtype="float32")
        white_direction = 255.0 - background
        direction_length_squared = float(np.sum(white_direction * white_direction))
        if direction_length_squared <= 0:
            return np.zeros(rgb.shape[:2], dtype=bool)
        white_mix = (
            np.sum(
                (rgb_float - background) * white_direction,
                axis=2,
            )
            / direction_length_squared
        )
        projected = background + white_mix[:, :, np.newaxis] * white_direction
        residual = np.linalg.norm(rgb_float - projected, axis=2)
        white_mix_uint8 = np.clip(white_mix * 255.0, 0, 255).astype("uint8")
        region_values = white_mix_uint8[region_mask]
        if not region_values.size:
            return np.zeros(rgb.shape[:2], dtype=bool)
        otsu_threshold, _ = cv2.threshold(
            region_values.reshape(-1, 1),
            0,
            255,
            cv2.THRESH_BINARY + cv2.THRESH_OTSU,
        )
        # Otsu separates the cell's background and glyph clusters, but JPEG
        # transition pixels can sit immediately above that boundary. Treating
        # those pixels as white thickens a zero until its lower counter closes
        # and the normalized glyph resembles a nine. Move a small distance
        # into the foreground cluster so the mask represents the white stroke,
        # rather than the compression fringe around it.
        cell_white_mix = max(
            SCORE_MIN_WHITE_MIX,
            float(otsu_threshold) / 255.0 + SCORE_WHITE_MIX_OTSU_MARGIN,
        )
        return (
            region_mask
            & (white_mix >= cell_white_mix)
            & (residual <= SCORE_WHITE_MIX_MAX_RESIDUAL)
        )

    red = rgb[:, :, 0]
    green = rgb[:, :, 1]
    blue = rgb[:, :, 2]
    spread = np.maximum.reduce([red, green, blue]) - np.minimum.reduce(
        [red, green, blue]
    )
    return region_mask & (red > 145) & (green > 145) & (blue > 95) & (spread < 120)


def _largest_component(mask, min_area: int):
    component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
        mask.astype("uint8"), 8
    )
    if component_count <= 1:
        return None
    areas = stats[1:, cv2.CC_STAT_AREA]
    component_index = 1 + int(np.argmax(areas))
    if int(areas.max()) < min_area:
        return None
    x, y, width, height, _ = stats[component_index]
    return labels[y : y + height, x : x + width] == component_index


def _digit_components(mask, min_area: int):
    component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
        mask.astype("uint8"), 8
    )
    components = []
    for component_index in range(1, component_count):
        x, y, width, height, area = stats[component_index]
        if int(area) < min_area:
            continue
        components.append((int(x), int(y), int(width), int(height), component_index))
    components.sort(key=lambda item: item[0])
    return tuple(components), labels


def _normalize_mask(mask, size: tuple[int, int]):
    image = Image.fromarray(mask.astype("uint8") * 255, "L")
    return np.asarray(image.resize(size, Image.Resampling.NEAREST)) > 0


def _score_digit_mask_entries(image, background_rgb=None, *, region_mask=None):
    threshold = _score_digit_threshold(image, background_rgb, region_mask)
    min_area = max(4, int(image.width * image.height * 0.012))
    components, labels = _digit_components(threshold, min_area=min_area)
    min_height = max(8, int(image.height * 0.35))
    min_width = max(2, int(image.width * 0.07))
    candidates = []
    for x, y, width, height, component_index in components:
        if height < min_height or width < min_width:
            continue
        candidates.append((x, y, width, height, component_index))

    # Stopped scoreboards add a white outline around the red penalty cell.
    # JPEG aliasing can detach most of that outline from the cell edge. Its
    # bounding box overlaps the real inset digit, unlike two adjacent digits.
    if len(candidates) > 1:
        inset_candidates = [
            candidate
            for candidate in candidates
            if candidate[0] > 0
            and candidate[1] > 0
            and candidate[0] + candidate[2] < image.width
            and candidate[1] + candidate[3] < image.height
        ]
        candidates = [
            candidate
            for candidate in candidates
            if not (
                (
                    candidate[0] + candidate[2] >= image.width - 1
                    and candidate[2] <= image.width * 0.18
                )
                or (
                    (
                        candidate[0] <= 0
                        or candidate[1] <= 0
                        or candidate[0] + candidate[2] >= image.width - 1
                        or candidate[1] + candidate[3] >= image.height
                    )
                    and any(
                        min(candidate[0] + candidate[2], inset[0] + inset[2])
                        > max(candidate[0], inset[0])
                        and candidate[2] >= inset[2] * 1.4
                        and candidate[3] >= inset[3] * 1.3
                        for inset in inset_candidates
                    )
                )
            )
        ]
    if not 1 <= len(candidates) <= 2:
        return ()

    masks = []
    for x, y, width, height, component_index in candidates:
        component_mask = labels[y : y + height, x : x + width] == component_index
        masks.append(
            ScoreDigitMask(
                _normalize_mask(component_mask, SCORE_TEMPLATE_SIZE),
                x,
                width,
                image.width,
                y,
                height,
                image.height,
            )
        )
    return tuple(masks)


def _font_paths() -> tuple[str, ...]:
    return tuple(str(path) for path in sorted(OCR_FONT_DIR.glob("*.ttf")))


def _render_digit_template(digit: int, font, size: tuple[int, int]):
    canvas = Image.new("L", (140, 140), 0)
    draw = ImageDraw.Draw(canvas)
    bbox = draw.textbbox((0, 0), str(digit), font=font)
    draw.text((10 - bbox[0], 10 - bbox[1]), str(digit), font=font, fill=255)
    glyph_box = canvas.getbbox()
    if glyph_box is None:
        return None
    return np.asarray(canvas.crop(glyph_box).resize(size, Image.Resampling.NEAREST)) > 0


def _top_cropped_template_masks(mask, size: tuple[int, int]):
    return tuple(
        (
            ratio,
            _normalize_mask(mask[max(1, int(size[1] * ratio)) :, :], size),
        )
        for ratio in (0.08, 0.12, 0.16, 0.20)
    )


def _pack_mask(mask) -> tuple[int, int]:
    flat = np.ascontiguousarray(mask.reshape(-1), dtype=np.uint8)
    packed_bytes = np.packbits(flat, bitorder="little").tobytes()
    return int.from_bytes(packed_bytes, "little"), int(flat.sum())


def _generated_templates(
    size: tuple[int, int],
    font_sizes: range,
    source_prefix: str,
    include_top_crop_variants: bool = False,
) -> list[DigitTemplate]:
    _require_fixed_digit_dependencies()
    templates = []
    for font_path in _font_paths():
        for font_size in font_sizes:
            try:
                font = ImageFont.truetype(font_path, font_size)
            except OSError:
                continue
            for digit in range(10):
                mask = _render_digit_template(digit, font, size)
                if mask is None:
                    continue
                packed, pixel_count = _pack_mask(mask)
                templates.append(
                    DigitTemplate(
                        digit,
                        packed,
                        pixel_count,
                        f"{source_prefix}:{Path(font_path).name}:{font_size}",
                    )
                )
                if include_top_crop_variants:
                    for ratio, cropped_mask in _top_cropped_template_masks(mask, size):
                        packed, pixel_count = _pack_mask(cropped_mask)
                        templates.append(
                            DigitTemplate(
                                digit,
                                packed,
                                pixel_count,
                                (
                                    f"{source_prefix}:{Path(font_path).name}:"
                                    f"{font_size}:top-crop-{ratio:.2f}"
                                ),
                            )
                        )
    if templates:
        return templates

    raise RuntimeError(f"no OCR digit fonts found in {OCR_FONT_DIR}")


def _packed_jaccard(mask: int, pixel_count: int, template: DigitTemplate) -> float:
    intersection = (mask & template.mask).bit_count()
    union = pixel_count + template.pixel_count - intersection
    return float(intersection / union) if union else 0.0


def _score_mask_looks_like_one(mask) -> bool:
    height, width = mask.shape
    left_third = mask[:, : max(1, width // 3)]
    lower_left = left_third[height // 2 :, :]
    right_third = mask[:, width - max(1, width // 3) :]
    # At four native pixels wide, one pixel of the stem can fall in the
    # normalized left third. A continuous lower stem still distinguishes that
    # compressed 1 from the varying-width lobes of a 3 or diagonal of a 7.
    stem = mask[height // 3 : (height * 5) // 6, :]
    straight_stem = bool(
        lower_left.mean() < 0.35
        and right_third.mean() > 0.40
        and np.mean(np.all(stem, axis=0)) >= 0.25
    )
    return bool(
        (lower_left.mean() < 0.05 and right_third.mean() > 0.40) or straight_stem
    )


def _score_digit_entry_looks_like_one(entry: ScoreDigitMask) -> bool:
    # Narrow penalty cells can be only twice the width of a 1. Check the
    # digit's own aspect ratio too, while retaining the stem-shape requirement.
    # Small compressed ones can occupy six columns across eleven rows.
    return bool(
        (
            entry.width <= int(entry.image_width * 0.42)
            or entry.width <= entry.height * 0.55
        )
        and _score_mask_looks_like_one(entry.mask)
    )


def _score_mask_looks_like_three(mask) -> bool:
    height, width = mask.shape
    left_third = mask[:, : max(1, width // 3)]
    middle_left = left_third[height // 3 : (height * 2) // 3, :]
    lower_left = left_third[height // 2 :, :]
    bottom_left = left_third[(height * 5) // 6 :, :]
    return bool(
        middle_left.mean() < 0.08
        and lower_left.mean() > 0.30
        and bottom_left.mean() < SCORE_THREE_MAX_BOTTOM_LEFT_DENSITY
    )


def _score_mask_hole_center_ys(mask) -> tuple[float, ...]:
    height, _ = mask.shape
    background = (~mask).astype("uint8")
    component_count, labels, _, centroids = cv2.connectedComponentsWithStats(
        background, 4
    )
    border_labels = set(int(value) for value in labels[0, :])
    border_labels.update(int(value) for value in labels[-1, :])
    border_labels.update(int(value) for value in labels[:, 0])
    border_labels.update(int(value) for value in labels[:, -1])
    return tuple(
        float(centroids[component_index][1] / height)
        for component_index in range(1, component_count)
        if component_index not in border_labels
    )


class FixedDigitClassifier:
    def __init__(
        self,
        size: tuple[int, int],
        font_sizes: range,
        source_prefix: str,
        templates: list[DigitTemplate] | None = None,
        include_top_crop_variants: bool = False,
    ):
        self.size = size
        self.templates = templates or _generated_templates(
            size,
            font_sizes,
            source_prefix,
            include_top_crop_variants=include_top_crop_variants,
        )

    def predict(
        self, mask, allowed_digits: frozenset[int] | None = None
    ) -> DigitPrediction:
        packed, pixel_count = _pack_mask(mask)
        best_digit = None
        best_similarity = 0.0
        best_source = "none"
        for template in self.templates:
            if allowed_digits is not None and template.digit not in allowed_digits:
                continue
            similarity = _packed_jaccard(packed, pixel_count, template)
            if similarity > best_similarity:
                best_digit = template.digit
                best_similarity = similarity
                best_source = template.source
        return DigitPrediction(best_digit, best_similarity, best_source)


class ScoreboardDigitReader:
    def __init__(
        self,
        classifier: FixedDigitClassifier | None = None,
        locator: ScoreboardLocator | None = None,
    ):
        self.classifier = classifier or FixedDigitClassifier(
            SCORE_TEMPLATE_SIZE, range(28, 50, 4), "score-font"
        )
        self.locator = locator or ScoreboardLocator()

    def read(self, image) -> ScoreboardDigitReading:
        if image is None:
            return ScoreboardDigitReading(None, (), False, None)

        layout = self.locator.locate(image)
        if layout is None:
            return ScoreboardDigitReading(
                None,
                tuple(DigitPrediction(None, 0.0, "none") for _ in range(6)),
                False,
                None,
            )
        return self._read_layout(image, layout)

    def _read_layout(self, image, layout: ScoreLayout) -> ScoreboardDigitReading:
        predictions = []
        for cell_region in layout.cells:
            cell = image.crop(cell_region.bounds)
            prediction = self._predict_score_cell(
                cell,
                cell_region.background_rgb,
                region_mask=cell_region.region_mask,
            )
            predictions.append(prediction)

        if any(prediction.digit is None for prediction in predictions):
            return ScoreboardDigitReading(None, tuple(predictions), True, layout)
        return ScoreboardDigitReading(
            tuple(prediction.digit for prediction in predictions),
            tuple(predictions),
            True,
            layout,
        )

    def _predict_score_cell(
        self,
        cell,
        background_rgb=None,
        *,
        region_mask=None,
    ) -> DigitPrediction:
        mask_entries = _score_digit_mask_entries(
            cell,
            background_rgb,
            region_mask=region_mask,
        )
        if not mask_entries:
            return DigitPrediction(None, 0.0, "none")
        digit_predictions = [
            self._predict_score_digit_entry(entry) for entry in mask_entries
        ]
        if any(prediction.digit is None for prediction in digit_predictions):
            return DigitPrediction(None, 0.0, "none")
        value = int("".join(str(prediction.digit) for prediction in digit_predictions))
        similarity = sum(
            prediction.similarity for prediction in digit_predictions
        ) / len(digit_predictions)
        source = "+".join(prediction.source for prediction in digit_predictions)
        if background_rgb is not None:
            source = f"{source}:score-contained-region"
        return DigitPrediction(value, similarity, source)

    def _predict_score_digit_entry(self, entry: ScoreDigitMask) -> DigitPrediction:
        if _score_digit_entry_looks_like_one(entry):
            one_prediction = self.classifier.predict(
                entry.mask, allowed_digits=frozenset((1,))
            )
            return DigitPrediction(
                1,
                one_prediction.similarity,
                f"{one_prediction.source}:score-one-geometry",
            )
        return self._predict_score_digit(entry.mask)

    def _predict_score_digit(self, mask) -> DigitPrediction:
        prediction = self.classifier.predict(mask)
        if prediction.digit in (6, 8, 9):
            hole_center_ys = _score_mask_hole_center_ys(mask)
            if prediction.digit in (6, 9) and len(hole_center_ys) == 2:
                upper, lower = sorted(hole_center_ys)
                eight_prediction = self.classifier.predict(
                    mask, allowed_digits=frozenset((8,))
                )
                # Small compressed eights can narrowly favor a six/nine
                # template. Two counters, one above and one below the waist,
                # distinguish an eight without overriding a strong match.
                if (
                    upper < 0.45
                    and lower > 0.55
                    and eight_prediction.similarity >= prediction.similarity - 0.05
                ):
                    return DigitPrediction(
                        8,
                        eight_prediction.similarity,
                        f"{eight_prediction.source}:score-eight-hole-geometry",
                    )
            if len(hole_center_ys) == 1 and (
                SCORE_ZERO_HOLE_MIN_CENTER_Y
                <= hole_center_ys[0]
                <= SCORE_ZERO_HOLE_MAX_CENTER_Y
            ):
                zero_prediction = self.classifier.predict(
                    mask, allowed_digits=frozenset((0,))
                )
                # Compression can move a nine's counter toward the middle,
                # or make a single-counter zero match an eight template.
                # A centered hole only resolves an ambiguous template match;
                # it must not override a substantially better six/nine match.
                if zero_prediction.similarity >= prediction.similarity - 0.05:
                    return DigitPrediction(
                        0,
                        zero_prediction.similarity,
                        f"{zero_prediction.source}:score-zero-hole-geometry",
                    )
            if prediction.digit == 6 and not hole_center_ys:
                five_prediction = self.classifier.predict(
                    mask, allowed_digits=frozenset((5,))
                )
                if (
                    five_prediction.digit == 5
                    and five_prediction.similarity
                    >= prediction.similarity - SCORE_FIVE_SIX_SIMILARITY_MARGIN
                ):
                    return DigitPrediction(
                        5,
                        five_prediction.similarity,
                        f"{five_prediction.source}:score-five-open-geometry",
                    )
        if prediction.digit == 8 and _score_mask_looks_like_three(mask):
            three_prediction = self.classifier.predict(
                mask, allowed_digits=frozenset((3,))
            )
            if (
                three_prediction.digit == 3
                and three_prediction.similarity
                >= prediction.similarity - SCORE_THREE_EIGHT_SIMILARITY_MARGIN
            ):
                return DigitPrediction(
                    3,
                    three_prediction.similarity,
                    f"{three_prediction.source}:score-three-shape",
                )
        if prediction.digit == 8 and len(_score_mask_hole_center_ys(mask)) != 2:
            return DigitPrediction(
                None,
                prediction.similarity,
                f"{prediction.source}:score-eight-missing-holes",
            )
        return prediction


class TimerLocator:
    """Locate timer digit runs from image structure instead of crop ratios."""

    MIN_COMPONENT_AREA = 6
    MIN_COMPONENT_HEIGHT = 8
    MIN_COMPONENT_WIDTH = 3
    # Thin serif sevens occupy slightly less than a quarter of their ink box.
    MIN_COMPONENT_DENSITY = 0.22
    MAX_COMPONENT_DENSITY = 0.90
    MAX_COMPONENT_ASPECT_RATIO = 1.05
    MAX_ARTIFACT_ROW_DENSITY = 0.55
    MIN_LOCAL_BACKGROUND_DENSITY = 0.08
    MIN_LOCAL_RED_BACKGROUND_DENSITY = 0.12
    # Small archived timer crops can have one-to-three pixels of natural
    # anti-aliasing/JPEG variation between otherwise aligned digits.  At the
    # common 20-24px digit height that produces a confidence just below 0.90.
    # Keep enough separation to reject the much smaller diagonal-window false
    # positives covered by the blank timer fixtures (at most 0.864).
    MIN_STRUCTURAL_CONFIDENCE = 0.88

    def _color_masks(self, image):
        rgb = np.asarray(image.convert("RGB"))
        red = rgb[:, :, 0]
        green = rgb[:, :, 1]
        blue = rgb[:, :, 2]
        red_int = red.astype("int16")
        green_int = green.astype("int16")
        blue_int = blue.astype("int16")
        red_background = (red > 130) & (green < 100) & (blue < 120)
        dark_red_background = (
            (red > 45)
            & (red < 180)
            & ((red_int - green_int) > 35)
            & ((red_int - blue_int) > 30)
        )
        black = (red < 70) & (green < 70) & (blue < 70)
        black &= self._red_display_support(red_background)
        running_seeds = (
            (green > 110)
            & (red < 120)
            & (blue < 130)
            & ((green_int - red_int) > 15)
            & ((green_int - blue_int) > 15)
        )
        # Hysteresis: faint/compressed edges may support a green digit, but
        # cannot establish one on their own. Requiring a substantial core of
        # saturated pixels keeps pale background noise out of the foreground.
        running_support = (
            (green > 70) & ((green_int - red_int) > 5) & ((green_int - blue_int) > 5)
        )
        running = self._seeded_foreground(running_seeds, running_support)
        running = self._join_detached_strokes(running)
        warm_seeds = (
            (red > 130)
            & (green > 80)
            & (blue < 150)
            & ((red_int - green_int) > 10)
            & ((red_int - blue_int) > 60)
            & ((green_int - blue_int) > 40)
        )
        # Chroma loss can split yellow zeroes and sever the lower serif of a
        # three. Weaker edges still require the same substantial seed core.
        warm_support = (
            (red > 100)
            & (green > 60)
            & ((red_int - green_int) > -10)
            & ((red_int - blue_int) > 30)
            & ((green_int - blue_int) > 20)
        )
        warm = self._seeded_foreground(warm_seeds, warm_support)
        return {
            "red_background": red_background,
            "dark_red_background": dark_red_background,
            "black": black,
            "white": self._seeded_foreground(
                (red > 180) & (green > 180) & (blue > 180),
                (red > 150) & (green > 150) & (blue > 150),
            ),
            "running": running,
            "warm": self._join_detached_strokes(warm),
            "dark_background": (red < 60) & (green < 60) & (blue < 60),
            "dark_blue_background": (blue > 60) & (red < 60) & (green < 80),
        }

    def _join_detached_strokes(self, mask):
        """Reconnect short compressed strokes within a single digit's bounds."""
        count, labels, stats, _ = cv2.connectedComponentsWithStats(
            mask.astype("uint8"), 8
        )
        repaired = mask.astype("uint8")
        for major in range(1, count):
            x, y, width, height, area = stats[major]
            if height < self.MIN_COMPONENT_HEIGHT or width > height:
                continue
            for minor in range(1, count):
                sx, sy, sw, sh, sa = stats[minor]
                if (
                    minor == major
                    or sh > height * 0.35
                    or sa < self.MIN_COMPONENT_AREA
                    or sa > area * 0.4
                    or min(x + width, sx + sw) - max(x, sx) < min(width, sw) * 0.1
                    or max(x + width, sx + sw) - min(x, sx) > height
                    or sy < y
                    # A lower stroke overlaps the main glyph vertically.
                    # Detached video below a complete digit must not extend it.
                    or sy >= y + height
                    or sy + sh > y + height * 1.35
                    or sy < y + height * 0.65
                ):
                    continue
                # Connect only a nearby pair of actual ink pixels, rather than
                # filling the bounding box or closing gaps between characters.
                a = np.argwhere(labels == major)
                b = np.argwhere(labels == minor)
                distances = ((a[:, None, :] - b[None, :, :]) ** 2).sum(axis=2)
                nearest = np.unravel_index(distances.argmin(), distances.shape)
                if distances[nearest] > max(2, height * 0.32) ** 2:
                    continue
                start, end = a[nearest[0]], b[nearest[1]]
                cv2.line(
                    repaired,
                    (int(start[1]), int(start[0])),
                    (int(end[1]), int(end[0])),
                    1,
                    1,
                )
        return repaired.astype(bool)

    def _seeded_foreground(self, seeds, support):
        component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
            support.astype("uint8"), 8
        )
        seed_counts = np.bincount(labels[seeds], minlength=component_count)
        accepted = (seed_counts >= self.MIN_COMPONENT_AREA) & (
            seed_counts >= stats[:, cv2.CC_STAT_AREA] * 0.25
        )
        accepted[0] = False
        return accepted[labels]

    def _red_display_support(self, red_background):
        """Fill broad red display bounds so black digits cannot leak into video."""
        support = np.zeros_like(red_background)
        component_count, _, stats, _ = cv2.connectedComponentsWithStats(
            red_background.astype("uint8"), 8
        )
        for component_index in range(1, component_count):
            x, y, width, height, area = stats[component_index]
            if (
                area < self.MIN_COMPONENT_AREA
                or width < height * 1.5
                or area / (width * height) < self.MIN_LOCAL_RED_BACKGROUND_DENSITY
            ):
                continue
            support[y : y + height, x : x + width] = True
        return support

    def _clean_foreground_mask(self, mask):
        mask = mask.copy()
        # Adjacent serif fours can touch at their crossbars. Separate a thin
        # central bridge only in a component roughly two digits wide; the
        # resulting digits still have to pass all layout/template checks.
        count, labels, stats, _ = cv2.connectedComponentsWithStats(
            mask.astype("uint8"), 8
        )
        for index in range(1, count):
            x, y, width, height, _ = stats[index]
            if height < self.MIN_COMPONENT_HEIGHT or not 1.2 <= width / height <= 2.1:
                continue
            component = labels[y : y + height, x : x + width] == index
            columns = component.sum(axis=0)
            start, end = int(width * 0.4), int(width * 0.6) + 1
            seam = start + int(np.argmin(columns[start:end]))
            bridge_rows = np.flatnonzero(component[:, seam])
            halves = (component[:, :seam], component[:, seam + 1 :])
            if (
                0 < len(bridge_rows) <= height * 0.22
                and bridge_rows.min() >= height * 0.5
                and bridge_rows.max() <= height * 0.85
                and all(
                    np.any(half[: max(1, height // 8)])
                    and np.any(half[-max(1, height // 8) :])
                    for half in halves
                )
            ):
                mask[y : y + height, x + seam] = False
        # A timer-frame edge can join several otherwise valid digits. Detect
        # dense rows inside unusually wide connected components so padding or
        # crop width cannot change whether the artifact is removed.
        for _ in range(2):
            component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
                mask.astype("uint8"), 8
            )
            changed = False
            for component_index in range(1, component_count):
                x, y, width, height, _area = stats[component_index]
                if width < height * 1.6:
                    continue
                component = labels[y : y + height, x : x + width] == component_index
                dense_rows = component.mean(axis=1) > self.MAX_ARTIFACT_ROW_DENSITY
                if not dense_rows.any():
                    continue
                row_indexes = np.where(dense_rows)[0] + y
                mask[row_indexes, x : x + width] = False
                changed = True
            if not changed:
                break
        return mask

    def foreground_mask(self, image, foreground: str):
        masks = self._color_masks(image)
        if foreground not in ("black", "white", "running", "warm"):
            raise ValueError(f"unknown timer foreground: {foreground}")
        return self._clean_foreground_mask(masks[foreground])

    def _component_boxes(self, mask):
        component_count, _, stats, _ = cv2.connectedComponentsWithStats(
            mask.astype("uint8"), 8
        )
        boxes = []
        for component_index in range(1, component_count):
            x, y, width, height, area = stats[component_index]
            if (
                area < self.MIN_COMPONENT_AREA
                or height < self.MIN_COMPONENT_HEIGHT
                or width < self.MIN_COMPONENT_WIDTH
                or area / (width * height) < self.MIN_COMPONENT_DENSITY
                or area / (width * height) > self.MAX_COMPONENT_DENSITY
                or width / height > self.MAX_COMPONENT_ASPECT_RATIO
            ):
                continue
            boxes.append(
                (
                    int(x),
                    int(y),
                    int(x + width),
                    int(y + height),
                )
            )
        return self._merge_horizontal_fragments(tuple(sorted(boxes)))

    @staticmethod
    def _merge_horizontal_fragments(boxes):
        """Join digit halves split by a narrow JPEG/color-threshold seam."""
        merged = []
        for box in boxes:
            if not merged:
                merged.append(box)
                continue

            previous = merged[-1]
            previous_height = previous[3] - previous[1]
            height = box[3] - box[1]
            vertical_overlap = min(previous[3], box[3]) - max(previous[1], box[1])
            horizontal_gap = box[0] - previous[2]
            combined_width = max(previous[2], box[2]) - min(previous[0], box[0])
            reference_height = max(previous_height, height)
            max_seam_width = max(1, int(round(min(previous_height, height) * 0.08)))

            if (
                # Overlapping ink bounds may be unrelated video behind a digit,
                # rather than two halves separated by a compression seam.
                0 <= horizontal_gap <= max_seam_width
                and vertical_overlap >= min(previous_height, height) * 0.80
                and combined_width
                <= reference_height * TimerLocator.MAX_COMPONENT_ASPECT_RATIO
            ):
                merged[-1] = (
                    min(previous[0], box[0]),
                    min(previous[1], box[1]),
                    max(previous[2], box[2]),
                    max(previous[3], box[3]),
                )
            else:
                merged.append(box)
        return tuple(merged)

    @staticmethod
    def _candidate_geometry(boxes):
        heights = [box[3] - box[1] for box in boxes]
        reference_height = float(np.median(heights))
        if (
            min(heights) < reference_height * 0.68
            or max(heights) > reference_height * 1.35
        ):
            return None

        tops = [box[1] for box in boxes]
        bottoms = [box[3] for box in boxes]
        if (
            max(tops) - min(tops) > reference_height * 0.35
            or max(bottoms) - min(bottoms) > reference_height * 0.35
        ):
            return None

        widths = [box[2] - box[0] for box in boxes]
        if min(widths) < reference_height * 0.22 or max(widths) > reference_height:
            return None

        gaps = [
            boxes[index + 1][0] - boxes[index][2] for index in range(len(boxes) - 1)
        ]
        if min(gaps) < -reference_height * 0.08:
            return None

        # Ink bounds are narrower for 1 than for the other digits. Compare
        # character centers so a pair of ones does not appear too far apart.
        # The colon occupies an extra character space before the final pair.
        centers = [(box[0] + box[2]) / 2 for box in boxes]
        for index, (left, right) in enumerate(zip(centers, centers[1:])):
            max_advance = 1.5 if index == len(boxes) - 3 else 1.1
            if right - left > reference_height * max_advance:
                return None

        span = boxes[-1][2] - boxes[0][0]
        max_span = reference_height * (4.4 if len(boxes) == 4 else 3.5)
        if span > max_span:
            return None

        height_score = 1 - (max(heights) - min(heights)) / reference_height
        alignment_score = 1 - (max(bottoms) - min(bottoms)) / reference_height
        confidence = max(0.0, min(1.0, (height_score + alignment_score) / 2))
        if confidence < TimerLocator.MIN_STRUCTURAL_CONFIDENCE:
            return None
        return int(round(reference_height)), confidence

    @staticmethod
    def _display_box(image_size, digit_boxes, reference_height):
        width, height = image_size
        padding = max(2, int(round(reference_height * 0.25)))
        return (
            max(0, min(box[0] for box in digit_boxes) - padding),
            max(0, min(box[1] for box in digit_boxes) - padding),
            min(width, max(box[2] for box in digit_boxes) + padding),
            min(height, max(box[3] for box in digit_boxes) + padding),
        )

    def _has_local_background(self, masks, foreground, display_box):
        left, top, right, bottom = display_box
        if right <= left or bottom <= top:
            return False
        region = (slice(top, bottom), slice(left, right))
        if foreground == "black":
            return bool(
                masks["red_background"][region].mean()
                >= self.MIN_LOCAL_RED_BACKGROUND_DENSITY
            )
        if foreground == "white":
            return bool(
                (
                    masks["dark_blue_background"][region]
                    | masks["dark_red_background"][region]
                ).mean()
                >= self.MIN_LOCAL_BACKGROUND_DENSITY
            )
        local_dark_background = (
            masks["dark_background"][region] | masks["dark_blue_background"][region]
        )
        if foreground == "warm":
            # Yellow digits use dark burgundy while running or bright red
            # while paused. Require background support inside the display.
            local_dark_background |= masks["dark_red_background"][region]
            local_dark_background |= masks["red_background"][region]
        return bool(local_dark_background.mean() >= self.MIN_LOCAL_BACKGROUND_DENSITY)

    def _candidate_groups(self, component_boxes):
        seen = set()
        for first_index, first in enumerate(component_boxes):
            first_height = first[3] - first[1]
            compatible = [first]
            for box in component_boxes[first_index + 1 :]:
                if box[0] - first[0] > first_height * 4.5:
                    break
                height = box[3] - box[1]
                if not first_height * 0.68 <= height <= first_height * 1.35:
                    continue
                if (
                    abs(box[1] - first[1]) > first_height * 0.35
                    or abs(box[3] - first[3]) > first_height * 0.35
                ):
                    continue
                compatible.append(box)

            for digit_count in (4, 3):
                if len(compatible) < digit_count:
                    continue
                for tail in combinations(compatible[1:], digit_count - 1):
                    boxes = (first, *tail)
                    if boxes in seen:
                        continue
                    seen.add(boxes)
                    geometry = self._candidate_geometry(boxes)
                    if geometry is not None:
                        yield boxes, geometry

    def locate_candidates(self, image) -> tuple[TimerLayout, ...]:
        if image is None:
            return ()

        masks = self._color_masks(image)
        layouts = []
        for foreground, state in (
            ("black", "stopped"),
            ("white", "stopped"),
            ("running", "running"),
            ("warm", "running"),
        ):
            foreground_mask = self._clean_foreground_mask(masks[foreground])
            component_boxes = self._component_boxes(foreground_mask)
            for digit_boxes, geometry in self._candidate_groups(component_boxes):
                reference_height, structural_confidence = geometry
                display_box = self._display_box(
                    image.size, digit_boxes, reference_height
                )
                if not self._has_local_background(masks, foreground, display_box):
                    continue
                candidate_state = state
                if foreground == "warm":
                    left, top, right, bottom = display_box
                    # This style keeps yellow digits when paused and switches
                    # the display to bright red. Dark burgundy alone is not a
                    # stopped signal: running warm clocks also use it.
                    if (
                        masks["red_background"][top:bottom, left:right].mean()
                        >= self.MIN_LOCAL_RED_BACKGROUND_DENSITY
                    ):
                        candidate_state = "stopped"
                layouts.append(
                    TimerLayout(
                        state=candidate_state,
                        foreground=foreground,
                        digit_boxes=digit_boxes,
                        display_box=display_box,
                        reference_digit_height=reference_height,
                        structural_confidence=structural_confidence,
                    )
                )
        return tuple(layouts)

    def locate(self, image) -> TimerLayout | None:
        candidates = self.locate_candidates(image)
        return max(
            candidates,
            key=lambda layout: (
                len(layout.digit_boxes),
                layout.structural_confidence,
            ),
            default=None,
        )


class TimerDigitReader:
    MINUTE_TENS_DIGITS = frozenset((0, 1))
    SECOND_TENS_DIGITS = frozenset(range(6))
    MIN_READING_CONFIDENCE = 0.65
    MIN_FOUR_DIGIT_LEADING_CONFIDENCE = 0.65

    def __init__(
        self,
        classifier: FixedDigitClassifier | None = None,
        locator: TimerLocator | None = None,
    ):
        self.classifier = classifier or FixedDigitClassifier(
            TIMER_TEMPLATE_SIZE,
            # Render small glyphs at their native resolution as well. Enlarging
            # an archived 20px glyph cannot restore the rasterization of a
            # 40px template, particularly for narrow strokes such as 1.
            range(16, 73, 2),
            "timer-font",
            include_top_crop_variants=True,
        )
        self.locator = locator or TimerLocator()

    @staticmethod
    def _looks_like_timer_six(mask) -> bool:
        return bool(
            mask[:14, 18:].mean() < 0.40
            and mask[:10, :].mean() < 0.50
            and mask[16:30, :].mean() > 0.60
        )

    def _predict_digit(
        self, mask, allowed_digits: frozenset[int] | None = None
    ) -> DigitPrediction:
        prediction = self.classifier.predict(mask, allowed_digits=allowed_digits)
        if (
            prediction.digit == 0
            and (allowed_digits is None or 6 in allowed_digits)
            and self._looks_like_timer_six(mask)
        ):
            return DigitPrediction(
                6,
                prediction.similarity,
                f"{prediction.source}:timer-six-shape",
            )
        return prediction

    @classmethod
    def _allowed_digits_for_timer_masks(
        cls, mask_count: int
    ) -> list[frozenset[int] | None]:
        allowed_digits = [None] * mask_count
        if mask_count == 3:
            allowed_digits[1] = cls.SECOND_TENS_DIGITS
        elif mask_count == 4:
            allowed_digits[0] = cls.MINUTE_TENS_DIGITS
            allowed_digits[2] = cls.SECOND_TENS_DIGITS
        return allowed_digits

    def read(self, image) -> TimerDigitReading:
        if image is None:
            return TimerDigitReading(None, None, (), None)

        layouts = self.locator.locate_candidates(image)
        four_digit_readings = [
            self._read_layout(image, layout)
            for layout in layouts
            if len(layout.digit_boxes) == 4
        ]
        valid_four_digit_readings = [
            reading
            for reading in four_digit_readings
            if reading.value is not None
            and self._reading_confidence(reading) >= self.MIN_READING_CONFIDENCE
            and reading.predictions[0].similarity
            >= self.MIN_FOUR_DIGIT_LEADING_CONFIDENCE
        ]
        if valid_four_digit_readings:
            return max(valid_four_digit_readings, key=self._reading_rank)

        three_digit_readings = [
            self._read_layout(image, layout)
            for layout in layouts
            if len(layout.digit_boxes) == 3
        ]
        valid_readings = [
            reading
            for reading in three_digit_readings
            if reading.value is not None
            and self._reading_confidence(reading) >= self.MIN_READING_CONFIDENCE
        ]
        if valid_readings:
            return max(valid_readings, key=self._reading_rank)
        readings = four_digit_readings + three_digit_readings
        if readings:
            best_reading = max(readings, key=self._reading_rank)
            return TimerDigitReading(
                "blank",
                None,
                best_reading.predictions,
                best_reading.layout,
            )
        return TimerDigitReading("blank", None, (), None)

    def _read_layout(self, image, layout: TimerLayout) -> TimerDigitReading:
        threshold = self.locator.foreground_mask(image, layout.foreground)
        masks = []
        narrow_stems = []
        for left, top, right, bottom in layout.digit_boxes:
            digit_region = threshold[top:bottom, left:right]
            component = self._digit_component(digit_region)
            if component is None:
                return TimerDigitReading("blank", None, (), layout)
            height, width = component.shape
            stem = component[height // 3 : height * 5 // 6]
            narrow_stems.append(
                width <= height * 0.45 and np.mean(np.all(stem, axis=0)) >= 0.25
            )
            masks.append(_normalize_mask(component, TIMER_TEMPLATE_SIZE))

        allowed_digits = self._allowed_digits_for_timer_masks(len(masks))
        predictions = tuple(
            self._predict_digit(mask, allowed)
            for mask, allowed in zip(masks, allowed_digits)
        )
        # Keep the native proportions: stretching a narrow serif one can make
        # its thick stem resemble the lobes of a three or eight.
        predictions = tuple(
            (
                DigitPrediction(
                    1, prediction.similarity, f"{prediction.source}:narrow-stem"
                )
                if narrow and (allowed is None or 1 in allowed)
                else prediction
            )
            for prediction, narrow, allowed in zip(
                predictions, narrow_stems, allowed_digits
            )
        )
        digits = [prediction.digit for prediction in predictions]
        if len(digits) == 3 and all(digit is not None for digit in digits):
            value = f"{digits[0]}:{digits[1]}{digits[2]}"
        elif len(digits) == 4 and all(digit is not None for digit in digits):
            minutes = digits[0] * 10 + digits[1]
            value = f"{minutes}:{digits[2]}{digits[3]}"
        else:
            return TimerDigitReading("blank", None, predictions, layout)

        state = "stopped" if value == "0:00" else layout.state
        return TimerDigitReading(state, value, predictions, layout)

    @staticmethod
    def _digit_component(digit_region):
        component_count, labels, stats, _ = cv2.connectedComponentsWithStats(
            digit_region.astype("uint8"), 8
        )
        region_height = digit_region.shape[0]
        full_height_components = [
            component_index
            for component_index in range(1, component_count)
            if stats[component_index, cv2.CC_STAT_HEIGHT] >= region_height * 0.80
        ]
        if len(full_height_components) > 1:
            return np.isin(labels, full_height_components)
        return _largest_component(digit_region, min_area=1)

    @staticmethod
    def _reading_confidence(reading: TimerDigitReading) -> float:
        if not reading.predictions:
            return 0.0
        return float(
            sum(prediction.similarity for prediction in reading.predictions)
            / len(reading.predictions)
        )

    @classmethod
    def _reading_rank(cls, reading: TimerDigitReading):
        structural_confidence = (
            reading.layout.structural_confidence if reading.layout is not None else 0.0
        )
        return cls._reading_confidence(reading), structural_confidence


class FrameImageTextParser:
    def __init__(self, parser_profile: str, score_engine: str, name_engine: str | None):
        self.parser_profile = parser_profile
        self.score_engine = score_engine
        self.name_engine = name_engine
        self._score_timer_cache = {}
        self._name_cache = {}
        self._paddle_ocr = None
        self._paddle_result_cache = None
        score_enabled = score_engine not in (None, "none")
        self.scoreboard_locator = ScoreboardLocator()
        self.score_reader = (
            ScoreboardDigitReader(locator=self.scoreboard_locator)
            if score_enabled
            else None
        )
        self.timer_reader = TimerDigitReader() if score_enabled else None
        if name_engine == "tesseract":
            import pytesseract  # noqa: F401
        elif name_engine == "paddle":
            _configure_paddle_runtime()
            import paddleocr  # noqa: F401

    @staticmethod
    def _image_cache_key(image_bytes):
        if image_bytes is None:
            return None
        if isinstance(image_bytes, bytes):
            return hashlib.blake2b(image_bytes, digest_size=16).digest()
        return repr(image_bytes)

    def _cache_attr(self, name: str):
        cache = getattr(self, name, None)
        if cache is None:
            cache = {}
            setattr(self, name, cache)
        return cache

    def _image_from_bytes(self, image_bytes):
        if not image_bytes:
            return None
        return Image.open(io.BytesIO(image_bytes)).convert("RGB")

    def _ocr(self, image, config: str = "") -> str:
        if image is None:
            return ""
        if self.name_engine == "paddle":
            return self._paddle_image_to_string(image)
        import pytesseract

        return pytesseract.image_to_string(image, config=config).strip()

    def _paddle_reader(self):
        reader = getattr(self, "_paddle_ocr", None)
        if reader is not None:
            return reader

        _configure_paddle_runtime()
        from paddleocr import PaddleOCR

        init_kwargs_options = (
            {
                "lang": "en",
                "ocr_version": "PP-OCRv5",
                "use_doc_orientation_classify": False,
                "use_doc_unwarping": False,
                "use_textline_orientation": False,
                "enable_mkldnn": False,
                "cpu_threads": 1,
                "device": "cpu",
            },
            {
                "lang": "en",
                "use_doc_orientation_classify": False,
                "use_doc_unwarping": False,
                "use_textline_orientation": False,
                "enable_mkldnn": False,
                "cpu_threads": 1,
                "device": "cpu",
            },
            {
                "use_angle_cls": True,
                "lang": "en",
                "enable_mkldnn": False,
                "cpu_threads": 1,
            },
            {"lang": "en"},
        )
        for kwargs in init_kwargs_options:
            try:
                reader = PaddleOCR(**kwargs)
                break
            except (TypeError, ValueError):
                reader = None
        if reader is None:
            reader = PaddleOCR()
        self._paddle_ocr = reader
        return reader

    def _paddle_ocr_result(self, image):
        if image is None:
            return None
        if Image is not None and hasattr(image, "convert"):
            image = image.convert("RGB")
        result_cache = getattr(self, "_paddle_result_cache", None)
        cache_key = None
        if result_cache is not None and hasattr(image, "tobytes"):
            cache_key = (
                image.size,
                hashlib.blake2b(image.tobytes(), digest_size=16).digest(),
            )
            if cache_key in result_cache:
                return result_cache[cache_key]
        ocr_input = (
            np.asarray(image) if np is not None and hasattr(image, "size") else image
        )
        reader = self._paddle_reader()
        try:
            result = reader.ocr(ocr_input, cls=True)
        except (TypeError, ValueError):
            result = reader.ocr(ocr_input)
        if cache_key is not None:
            result_cache[cache_key] = result
        return result

    def _paddle_image_to_string(self, image) -> str:
        result = self._paddle_ocr_result(image)
        return "\n".join(
            text
            for text, _confidence in self._paddle_text_items(result)
            if text.strip()
        ).strip()

    def _paddle_name_texts(self, score_image, name_layout: NameRegionLayout):
        if score_image is None or not hasattr(score_image, "crop"):
            return

        crop = score_image.crop(name_layout.column_box)
        yield self._ocr(crop)
        prepared = self._prepare_paddle_retry_image(crop)
        if prepared is not None:
            yield self._ocr(prepared)

    def _paddle_name_fields(
        self, score_image, name_layout: NameRegionLayout
    ) -> tuple[str, dict]:
        direct_text, direct_fields = self._paddle_direct_row_name_fields(
            score_image, name_layout
        )
        if direct_fields:
            return direct_text, direct_fields

        box_text, box_fields = self._paddle_box_name_fields(score_image, name_layout)
        if box_fields:
            return box_text, box_fields

        first_text = ""
        compact_top_name = None
        for text in self._paddle_name_texts(score_image, name_layout):
            if not first_text:
                first_text = text
            fields = self._complete_athlete_name_fields(
                self._parse_names(
                    text,
                    allow_two_line_fallback=name_layout.use_scaled_retry,
                    reject_lowercase_artifacts=name_layout.use_scaled_retry,
                    allow_victory=False,
                )
            )
            if fields:
                return text, fields
            if name_layout.use_scaled_retry:
                parsed_names = self._parse_names(
                    text,
                    allow_two_line_fallback=False,
                    allow_victory=False,
                )
                if parsed_names.get("top_athlete_name") and not parsed_names.get(
                    "bottom_athlete_name"
                ):
                    compact_top_name = parsed_names["top_athlete_name"]
        row_text, row_fields = self._paddle_row_name_fields(
            score_image,
            name_layout,
            top_name_fallback=compact_top_name,
        )
        if row_fields:
            return (
                "\n".join(part for part in (first_text, row_text) if part),
                row_fields,
            )
        return first_text, {}

    def _paddle_recognize_lines(self, images) -> list[str] | None:
        if np is None or not images:
            return None
        reader = self._paddle_reader()
        # PaddleOCR 3.7 keeps the loaded recognizer on its pipeline. Using it here
        # avoids rerunning text detection for crops that already contain one row.
        # Keep this optional so a future PaddleOCR layout falls back to full OCR.
        pipeline = getattr(reader, "paddlex_pipeline", None)
        recognizer = getattr(pipeline, "text_rec_model", None)
        if recognizer is None:
            return None

        recognition_inputs = []
        for image in images:
            if image is None or not hasattr(image, "convert"):
                return None
            rgb = np.asarray(image.convert("RGB"))
            recognition_inputs.append(rgb[:, :, ::-1].copy())
        try:
            results = list(recognizer(recognition_inputs))
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        if len(results) != len(images):
            return None

        texts = []
        for result in results:
            if hasattr(result, "get"):
                text = result.get("rec_text", "")
            else:
                text = getattr(result, "rec_text", "")
            texts.append(str(text or "").strip())
        return texts

    def _paddle_direct_row_name_fields(
        self, score_image, name_layout: NameRegionLayout
    ) -> tuple[str, dict]:
        if score_image is None or not hasattr(score_image, "crop"):
            return "", {}
        if not name_layout.use_scaled_retry:
            return "", {}

        top_crop = score_image.crop(name_layout.line_boxes[0])
        bottom_crop = score_image.crop(name_layout.line_boxes[1])
        expanded_bottom_crop = score_image.crop(name_layout.expanded_row_boxes[1])
        image_groups = (
            (
                "top_athlete_name",
                [
                    top_crop,
                    self._prepare_paddle_retry_image(top_crop),
                    self._prepare_paddle_scaled_retry_image(top_crop),
                ],
            ),
            (
                "bottom_athlete_name",
                [
                    bottom_crop,
                    self._prepare_paddle_retry_image(bottom_crop),
                    self._prepare_paddle_scaled_retry_image(expanded_bottom_crop),
                    self._prepare_paddle_scaled_retry_image(bottom_crop),
                ],
            ),
        )
        images = [image for _field_name, group in image_groups for image in group]
        texts = self._paddle_recognize_lines(images)
        if texts is None:
            return "", {}

        fields = {}
        offset = 0
        for field_name, group in image_groups:
            candidates = []
            for text in texts[offset : offset + len(group)]:
                row_candidate = self._name_from_row_text(text)
                if row_candidate:
                    candidates.append(row_candidate)
                if field_name == "bottom_athlete_name":
                    item_candidate = self._name_from_paddle_item_text(
                        " ".join(text.splitlines())
                    )
                    if item_candidate:
                        candidates.append(item_candidate)
            offset += len(group)
            if candidates:
                fields[field_name] = max(
                    candidates,
                    key=lambda candidate: (
                        self._name_candidate_score(candidate),
                        len(candidate),
                    ),
                )

        return "\n".join(
            text for text in texts if text
        ), self._complete_athlete_name_fields(fields)

    def _paddle_row_name_fields(
        self,
        score_image,
        name_layout: NameRegionLayout,
        *,
        top_name_fallback: str | None = None,
    ) -> tuple[str, dict]:
        if score_image is None or not hasattr(score_image, "crop"):
            return "", {}

        row_fields = {}
        row_texts = []
        use_scaled_retry = name_layout.use_scaled_retry
        row_box_groups = [
            ("top_athlete_name", [name_layout.line_boxes[0]]),
            ("bottom_athlete_name", [name_layout.line_boxes[1]]),
        ]
        if use_scaled_retry:
            row_box_groups[1][1].append(name_layout.expanded_row_boxes[1])

        for field_name, boxes in row_box_groups:
            name_candidates = []
            crop = score_image.crop(boxes[0])
            base_images = [crop, self._prepare_paddle_retry_image(crop)]

            def read_candidate(image):
                if image is None:
                    return None
                text = self._ocr(image)
                if text:
                    row_texts.append(text)
                name_candidate = self._name_from_row_text(text)
                if (
                    not name_candidate
                    and use_scaled_retry
                    and field_name == "bottom_athlete_name"
                ):
                    name_candidate = self._name_from_paddle_item_text(
                        " ".join(text.splitlines())
                    )
                return name_candidate

            for image in base_images:
                name_candidate = read_candidate(image)
                if name_candidate:
                    name_candidates.append(name_candidate)
                    if not use_scaled_retry and not self._needs_name_retry(
                        name_candidate
                    ):
                        break

            if use_scaled_retry and not self._name_candidates_agree(name_candidates):
                scaled_retry_images = [
                    self._prepare_paddle_scaled_retry_image(score_image.crop(box))
                    for box in boxes[1:]
                ]
                scaled_retry_images.append(
                    self._prepare_paddle_scaled_retry_image(crop)
                )
                for image in scaled_retry_images:
                    name_candidate = read_candidate(image)
                    if name_candidate:
                        name_candidates.append(name_candidate)
            if name_candidates:
                row_fields[field_name] = max(
                    name_candidates, key=self._name_candidate_score
                )
        if top_name_fallback and not row_fields.get("top_athlete_name"):
            row_fields["top_athlete_name"] = top_name_fallback

        return "\n".join(row_texts), self._complete_athlete_name_fields(row_fields)

    def _paddle_box_name_fields(
        self, score_image, name_layout: NameRegionLayout
    ) -> tuple[str, dict]:
        if score_image is None or not hasattr(score_image, "crop"):
            return "", {}

        crop = score_image.crop(name_layout.column_box)
        result = self._paddle_ocr_result(crop)
        items = [
            item
            for item in self._paddle_text_items_with_boxes(result)
            if item.text.strip() and item.box is not None
        ]
        if not items:
            return "", {}

        items.sort(key=lambda item: (item.box[1], item.box[0]))
        text = "\n".join(item.text for item in items)
        row_items = {
            "top_athlete_name": [],
            "bottom_athlete_name": [],
        }
        column_top = name_layout.column_box[1]
        for item in items:
            y_center = column_top + (item.box[1] + item.box[3]) / 2
            if y_center < name_layout.row_boundary:
                row_items["top_athlete_name"].append(item)
            else:
                row_items["bottom_athlete_name"].append(item)

        fields = {}
        for field_name, candidates in row_items.items():
            name = self._best_paddle_row_name(candidates)
            if name:
                fields[field_name] = name
        return text, self._complete_athlete_name_fields(fields)

    def _best_paddle_row_name(self, items: list[PaddleTextItem]) -> str | None:
        candidates = []
        for item in self._paddle_row_line_items(items):
            name = self._name_from_paddle_item_text(item.text)
            if not name:
                continue
            candidates.append((name, self._looks_like_team_line(name)))
        if not candidates:
            return None
        for name, is_team_line in candidates:
            if not is_team_line:
                return name
        return candidates[0][0]

    def _paddle_row_line_items(
        self, items: list[PaddleTextItem]
    ) -> list[PaddleTextItem]:
        line_groups = []
        for item in sorted(items, key=lambda item: (item.box[1], item.box[0])):
            y_center = (item.box[1] + item.box[3]) / 2
            height = max(1.0, item.box[3] - item.box[1])
            for group in line_groups:
                threshold = max(6.0, group["height"], height) * 0.75
                if abs(y_center - group["y_center"]) <= threshold:
                    group["items"].append(item)
                    group["y_center"] = sum(
                        (group_item.box[1] + group_item.box[3]) / 2
                        for group_item in group["items"]
                    ) / len(group["items"])
                    group["height"] = max(group["height"], height)
                    break
            else:
                line_groups.append(
                    {
                        "items": [item],
                        "y_center": y_center,
                        "height": height,
                    }
                )

        line_items = []
        for group in line_groups:
            group_items = sorted(group["items"], key=lambda item: item.box[0])
            text = " ".join(
                item.text.strip() for item in group_items if item.text.strip()
            )
            if not text:
                continue
            xs = [
                coordinate
                for item in group_items
                for coordinate in (item.box[0], item.box[2])
            ]
            ys = [
                coordinate
                for item in group_items
                for coordinate in (item.box[1], item.box[3])
            ]
            scores = [
                item.confidence
                for item in group_items
                if isinstance(item.confidence, (int, float))
            ]
            confidence = sum(scores) / len(scores) if scores else None
            line_items.append(
                PaddleTextItem(
                    text,
                    confidence,
                    (min(xs), min(ys), max(xs), max(ys)),
                )
            )
        return sorted(line_items, key=lambda item: (item.box[1], item.box[0]))

    def _name_from_paddle_item_text(self, text: str) -> str | None:
        line = self._clean_text_line(text)
        if line is None:
            return None
        tokens = line.split()
        if len(tokens) >= 3:
            last_letters = re.sub(r"[^\w]|[\d_]", "", tokens[-1])
            if len(last_letters) == 1 and re.search(r"\.{2,}\s*$", text):
                line = " ".join(tokens[:-1])
                tokens = line.split()
        substantial_tokens = [
            token for token in tokens if len(re.sub(r"[^\w]|[\d_]", "", token)) >= 2
        ]
        if len(substantial_tokens) < 2:
            return None
        if self._looks_like_junk_name_line(line):
            return None
        return line

    def _prepare_paddle_retry_image(self, image):
        if image is None or ImageOps is None:
            return None
        return ImageOps.autocontrast(ImageOps.grayscale(image)).convert("RGB")

    def _prepare_paddle_scaled_retry_image(self, image):
        if image is None or ImageOps is None:
            return None
        prepared = ImageOps.autocontrast(ImageOps.grayscale(image))
        return prepared.resize(
            (
                prepared.width * PADDLE_ROW_NAME_RETRY_SCALE,
                prepared.height * PADDLE_ROW_NAME_RETRY_SCALE,
            ),
            Image.Resampling.LANCZOS,
        ).convert("RGB")

    @classmethod
    def _paddle_text_items(cls, result):
        return [
            (item.text, item.confidence)
            for item in cls._paddle_text_items_with_boxes(result)
        ]

    @classmethod
    def _paddle_text_items_with_boxes(cls, result):
        if result is None:
            return []
        if isinstance(result, dict):
            if "rec_texts" in result:
                texts = result.get("rec_texts") or []
                scores = result.get("rec_scores") or []
                boxes = cls._paddle_result_boxes(result)
                return [
                    PaddleTextItem(
                        str(text),
                        scores[index] if index < len(scores) else None,
                        (
                            cls._paddle_box_bounds(boxes[index])
                            if index < len(boxes)
                            else None
                        ),
                    )
                    for index, text in enumerate(texts)
                    if text
                ]
            if isinstance(result.get("text"), str):
                return [
                    PaddleTextItem(
                        result["text"],
                        result.get("score", result.get("confidence")),
                        cls._paddle_box_bounds(cls._paddle_result_box(result)),
                    )
                ]
            items = []
            for value in result.values():
                items.extend(cls._paddle_text_items_with_boxes(value))
            return items
        if isinstance(result, (list, tuple)):
            if (
                len(result) >= 2
                and isinstance(result[0], str)
                and isinstance(result[1], (int, float))
            ):
                return [PaddleTextItem(result[0], result[1])]
            if (
                len(result) >= 2
                and isinstance(result[1], (list, tuple))
                and len(result[1]) >= 2
                and isinstance(result[1][0], str)
            ):
                return [
                    PaddleTextItem(
                        result[1][0],
                        result[1][1],
                        cls._paddle_box_bounds(result[0]),
                    )
                ]
            items = []
            for value in result:
                items.extend(cls._paddle_text_items_with_boxes(value))
            return items
        return []

    @staticmethod
    def _paddle_result_boxes(result: dict):
        for key in ("rec_boxes", "rec_polys", "dt_polys"):
            if key in result and result[key] is not None:
                return result[key]
        return []

    @staticmethod
    def _paddle_result_box(result: dict):
        for key in ("box", "bbox", "points"):
            if key in result and result[key] is not None:
                return result[key]
        return None

    @classmethod
    def _paddle_box_bounds(cls, box):
        if box is None:
            return None
        if np is not None and isinstance(box, np.ndarray):
            box = box.tolist()
        if isinstance(box, (list, tuple)):
            if len(box) == 4 and all(isinstance(value, (int, float)) for value in box):
                x1, y1, x2, y2 = box
                return (float(x1), float(y1), float(x2), float(y2))
            points = cls._paddle_box_points(box)
            if points:
                xs = [point[0] for point in points]
                ys = [point[1] for point in points]
                return (min(xs), min(ys), max(xs), max(ys))
        return None

    @classmethod
    def _paddle_box_points(cls, value):
        if np is not None and isinstance(value, np.ndarray):
            value = value.tolist()
        if not isinstance(value, (list, tuple)):
            return []
        if len(value) >= 2 and all(
            isinstance(component, (int, float)) for component in value[:2]
        ):
            return [(float(value[0]), float(value[1]))]
        points = []
        for item in value:
            points.extend(cls._paddle_box_points(item))
        return points

    def _prepare_name_ocr_image(self, image):
        if image is None:
            return None
        if Image is None or ImageOps is None:
            return image

        prepared = ImageOps.autocontrast(ImageOps.grayscale(image))
        return prepared.resize(
            (prepared.width * NAME_OCR_SCALE, prepared.height * NAME_OCR_SCALE),
            Image.Resampling.LANCZOS,
        )

    def _name_from_row_text(
        self, text: str, *, reject_lowercase_artifacts: bool = False
    ) -> str | None:
        for raw_line in text.splitlines():
            cleaned_line = self._clean_name_line(
                raw_line,
                reject_lowercase_artifacts=reject_lowercase_artifacts,
            )
            if cleaned_line:
                return cleaned_line
        return None

    def _complete_athlete_name_fields(self, fields: dict) -> dict:
        if fields.get("top_athlete_name") == "Victory" and fields.get(
            "bottom_athlete_name"
        ):
            complete_fields = {
                "top_athlete_name": "Victory",
                "bottom_athlete_name": fields["bottom_athlete_name"],
            }
            if fields.get("bottom_team_name"):
                complete_fields["bottom_team_name"] = fields["bottom_team_name"]
            return complete_fields
        if fields.get("top_athlete_name") and fields.get("bottom_athlete_name"):
            return {
                "top_athlete_name": fields["top_athlete_name"],
                "bottom_athlete_name": fields["bottom_athlete_name"],
            }
        return {}

    def _ocr_name_fields(
        self, score_image, name_layout: NameRegionLayout
    ) -> tuple[str, dict]:
        if (
            score_image is None
            or not hasattr(score_image, "crop")
            or not hasattr(score_image, "size")
        ):
            return "", {}

        column_text = ""
        column_fields = {}
        compact_name_column = name_layout.use_scaled_retry
        if self.name_engine == "paddle":
            previous_result_cache = getattr(self, "_paddle_result_cache", None)
            self._paddle_result_cache = {}
            try:
                return self._paddle_name_fields(score_image, name_layout)
            finally:
                self._paddle_result_cache = previous_result_cache

        compact_top_name = None
        column_image = self._prepare_name_ocr_image(
            score_image.crop(name_layout.column_box)
        )
        column_text = self._ocr(column_image, "--psm 6")
        parsed_names = self._parse_names(
            column_text,
            allow_two_line_fallback=compact_name_column,
            reject_lowercase_artifacts=compact_name_column,
            allow_victory=False,
        )
        if (
            compact_name_column
            and parsed_names.get("top_athlete_name")
            and parsed_names.get("top_athlete_name")
            == parsed_names.get("bottom_athlete_name")
        ):
            parsed_names.pop("bottom_athlete_name", None)
        if (
            compact_name_column
            and parsed_names.get("top_athlete_name")
            and not parsed_names.get("bottom_athlete_name")
        ):
            compact_top_name = parsed_names["top_athlete_name"]
        column_fields = self._complete_athlete_name_fields(parsed_names)

        if compact_name_column:
            if column_fields:
                return column_text, column_fields
            compact_row_fields = self._compact_row_name_fields(
                score_image,
                name_layout,
                top_name_fallback=compact_top_name,
            )
            if compact_row_fields:
                return column_text, compact_row_fields

        row_fields = {}
        row_texts = []
        for field_name, box in zip(
            ("top_athlete_name", "bottom_athlete_name"),
            name_layout.line_boxes,
        ):
            name_image = self._prepare_name_ocr_image(score_image.crop(box))
            row_text_parts = []
            name_candidates = []
            for config in ("--psm 7", "--psm 6"):
                text = self._ocr(name_image, config)
                if text:
                    row_text_parts.append(text)
                name_candidate = self._name_from_row_text(text)
                if name_candidate:
                    name_candidates.append(name_candidate)
                    if not self._needs_name_retry(name_candidate):
                        break
            if name_candidates and self._needs_name_retry(name_candidates[-1]):
                text = self._ocr(name_image, "--psm 11")
                if text:
                    row_text_parts.append(text)
                name_candidate = self._name_from_row_text(text)
                if name_candidate:
                    name_candidates.append(name_candidate)
            row_text = "\n".join(row_text_parts)
            name = None
            if name_candidates:
                name = max(name_candidates, key=self._name_candidate_score)
            if row_text:
                row_texts.append(row_text)
            if name:
                row_fields[field_name] = name
        text = "\n".join([column_text, *row_texts]).strip()
        fields = self._complete_athlete_name_fields(row_fields)
        if fields:
            return text, fields

        return text, column_fields

    def _ocr_victory_fields(self, score_image) -> tuple[str, dict]:
        if score_image is None:
            return "", {}
        text = self._ocr(score_image, "--psm 6")
        fields = self._complete_athlete_name_fields(self._parse_victory_names(text))
        return text, fields

    def _clean_text_line(self, line: str) -> str | None:
        line = re.sub(r"[|_]+", " ", line)
        tokens = []
        for token in line.split():
            token = token.strip("\"'‘’“”`´,:;()[]{}<>")
            if re.search(r"\d", token):
                break
            if not re.match(r"^[^\W\d_](?:[^\W\d_]|['.,:-])*$", token):
                continue
            tokens.append(token)
        line = " ".join(tokens)
        line = re.sub(r"\s+", " ", line).strip(" -:")
        line = line.strip(" -:.,'")
        alpha_tokens = line.split()
        if len(alpha_tokens) >= 4:
            first_two_letters = [
                re.sub(r"[^A-Za-z]", "", token) for token in alpha_tokens[:2]
            ]
            rest_lengths = [
                len(re.sub(r"[^A-Za-z]", "", token)) for token in alpha_tokens[2:]
            ]
            if (
                all(
                    len(letters) >= 2 and letters == letters.upper()
                    for letters in first_two_letters
                )
                and rest_lengths
                and all(length <= 2 for length in rest_lengths)
            ):
                line = " ".join(alpha_tokens[:2]).strip(" -:.,'")
                alpha_tokens = line.split()
        if not re.search(r"[^\W\d_]", line):
            return None
        if re.fullmatch(
            r"(?:P|PTS|POINTS|A|ADV|ADVANTAGES|PEN|PENALTIES|SCORE|TIME|TIMER)"
            r"(?:\s+|/|-|:)*",
            line,
            flags=re.IGNORECASE,
        ):
            return None
        if self._looks_like_junk_name_line(line):
            return None
        total_letters = sum(
            len(re.sub(r"[^\w]|[\d_]", "", token)) for token in alpha_tokens
        )
        if total_letters < 6:
            return None
        return line

    def _clean_name_line(
        self, line: str, *, reject_lowercase_artifacts: bool = False
    ) -> str | None:
        line = self._clean_text_line(line)
        if line is None:
            return None
        if reject_lowercase_artifacts and self._looks_like_lowercase_ocr_artifact(line):
            return None
        alpha_tokens = line.split()
        substantial_tokens = [
            token
            for token in alpha_tokens
            if len(re.sub(r"[^\w]|[\d_]", "", token)) >= 2
        ]
        if len(substantial_tokens) < 2:
            return None
        uppercase_prefix = self._uppercase_name_prefix(alpha_tokens)
        if len(uppercase_prefix) >= 2:
            line = " ".join(uppercase_prefix)
            line = re.sub(r"\.+$", "", line).strip(" -:.,'")
        if self._looks_like_junk_name_line(line):
            return None
        return line

    @staticmethod
    def _uppercase_name_prefix(tokens: list[str]) -> list[str]:
        prefix = []
        for token in tokens:
            letters = re.sub(r"[^\w]|[\d_]", "", token)
            if len(letters) < 2 or letters != letters.upper():
                break
            prefix.append(token)
        return prefix

    @classmethod
    def _needs_name_retry(cls, name: str) -> bool:
        tokens = name.split()
        if not tokens:
            return True
        letter_count = sum(len(re.sub(r"[^\w]|[\d_]", "", token)) for token in tokens)
        if letter_count < 10:
            return True
        first_letters = re.sub(r"[^\w]|[\d_]", "", tokens[0])
        if len(first_letters) < 2 or first_letters != first_letters.upper():
            return False
        return len(cls._uppercase_name_prefix(tokens)) < 2

    @classmethod
    def _name_candidates_agree(cls, candidates: list[str]) -> bool:
        return (
            len(candidates) >= 2
            and candidates[-1] == candidates[-2]
            and not cls._needs_name_retry(candidates[-1])
        )

    @classmethod
    def _name_candidate_score(cls, name: str) -> int:
        tokens = name.split()
        uppercase_prefix = cls._uppercase_name_prefix(tokens)
        if len(uppercase_prefix) >= 2:
            return 100 + sum(
                len(re.sub(r"[^\w]|[\d_]", "", token)) for token in uppercase_prefix
            )
        return sum(len(re.sub(r"[^\w]|[\d_]", "", token)) for token in tokens)

    @classmethod
    def _looks_like_junk_name_line(cls, name: str) -> bool:
        tokens = name.split()
        token_lengths = [sum(1 for char in token if char.isalpha()) for token in tokens]
        token_lengths = [length for length in token_lengths if length]
        if len(token_lengths) < 4:
            return False
        short_count = sum(length <= 3 for length in token_lengths)
        long_count = sum(length >= 5 for length in token_lengths)
        if short_count > len(token_lengths) // 2 and long_count <= 1:
            normalized_tokens = [
                "".join(
                    char
                    for char in unicodedata.normalize("NFKD", token)
                    if not unicodedata.combining(char)
                ).upper()
                for token in tokens
            ]
            name_particles = {
                "DA",
                "DAS",
                "DE",
                "DEL",
                "DI",
                "DO",
                "DOS",
                "DU",
                "E",
                "LA",
                "LE",
                "SA",
                "VAN",
                "VON",
            }
            substantial_name_tokens = [
                token
                for token in normalized_tokens
                if len(re.sub(r"[^A-Z]", "", token)) >= 4
            ]
            short_tokens = [
                token
                for token in normalized_tokens
                if 0 < len(re.sub(r"[^A-Z]", "", token)) <= 3
            ]
            if (
                len(substantial_name_tokens) >= 2
                and short_tokens
                and all(token in name_particles for token in short_tokens)
            ):
                return False
        return short_count > len(token_lengths) // 2 and long_count <= 1

    @staticmethod
    def _looks_like_lowercase_ocr_artifact(name: str) -> bool:
        letters = re.sub(r"[^A-Za-z]", "", name)
        if len(letters) < 6:
            return False
        lowercase_count = sum(letter.islower() for letter in letters)
        uppercase_count = sum(letter.isupper() for letter in letters)
        return lowercase_count >= 6 and lowercase_count >= max(1, uppercase_count * 3)

    def _compact_row_name_candidate(self, score_image, box) -> str | None:
        name_image = self._prepare_name_ocr_image(score_image.crop(box))
        for config in ("--psm 7", "--psm 6"):
            candidate = self._name_from_row_text(
                self._ocr(name_image, config),
                reject_lowercase_artifacts=True,
            )
            if candidate:
                return candidate
        return None

    def _first_compact_row_name(self, score_image, boxes) -> str | None:
        for box in boxes:
            candidate = self._compact_row_name_candidate(score_image, box)
            if candidate:
                return candidate
        return None

    def _compact_row_name_fields(
        self,
        score_image,
        name_layout: NameRegionLayout,
        *,
        top_name_fallback: str | None = None,
    ) -> dict:
        if score_image is None or not hasattr(score_image, "crop"):
            return {}

        top_boxes = (
            name_layout.line_boxes[0],
            name_layout.expanded_row_boxes[0],
        )
        bottom_boxes = (
            name_layout.line_boxes[1],
            name_layout.expanded_row_boxes[1],
        )
        top_name = self._first_compact_row_name(score_image, top_boxes)
        if not top_name:
            top_name = top_name_fallback
        bottom_name = self._first_compact_row_name(score_image, bottom_boxes)
        return self._complete_athlete_name_fields(
            {
                "top_athlete_name": top_name,
                "bottom_athlete_name": bottom_name,
            }
        )

    def _is_victory_line(self, line: str) -> bool:
        letters = re.sub(r"[^A-Za-z]", "", line).lower()
        return letters == "victory" or letters == "ictory"

    def _parse_victory_names(self, text: str) -> dict:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            if not self._is_victory_line(line):
                continue

            content_lines = []
            for raw_line in lines[index + 1 :]:
                cleaned_line = self._clean_name_line(raw_line)
                if cleaned_line:
                    content_lines.append(cleaned_line)
                if len(content_lines) >= 2:
                    break

            if content_lines:
                fields = {
                    "top_athlete_name": "Victory",
                    "bottom_athlete_name": content_lines[0],
                }
                if len(content_lines) >= 2:
                    fields["bottom_team_name"] = content_lines[1]
                return fields
        return {}

    @staticmethod
    def _athlete_team_line_fields(lines: list[str]) -> dict:
        if len(lines) < 4:
            return {}
        if len(lines) >= 5:
            if FrameImageTextParser._looks_like_team_line(
                lines[2]
            ) and FrameImageTextParser._looks_like_team_line(lines[4]):
                return {
                    "top_athlete_name": f"{lines[0]} {lines[1]}",
                    "bottom_athlete_name": lines[3],
                }
            if FrameImageTextParser._looks_like_team_line(
                lines[1]
            ) and FrameImageTextParser._looks_like_team_line(lines[4]):
                return {
                    "top_athlete_name": lines[0],
                    "bottom_athlete_name": f"{lines[2]} {lines[3]}",
                }
        return {
            "top_athlete_name": lines[0],
            "bottom_athlete_name": lines[2],
        }

    @staticmethod
    def _looks_like_team_line(line: str) -> bool:
        normalized = unicodedata.normalize("NFKD", line)
        normalized = "".join(
            char for char in normalized if not unicodedata.combining(char)
        )
        normalized = re.sub(r"[^a-z0-9]+", " ", normalized.lower()).strip()
        team_terms = (
            "academy",
            "alliance",
            "barra",
            "bjj",
            "champ",
            "checkmat",
            "college",
            "fight sports",
            "gracie",
            "jiu jitsu",
            "nexo",
            "nova uniao",
            "pro training",
            "team",
        )
        return any(term in normalized for term in team_terms)

    def _parse_names(
        self,
        text: str,
        *,
        allow_two_line_fallback: bool = True,
        reject_lowercase_artifacts: bool = False,
        allow_victory: bool = True,
    ) -> dict:
        if self.name_engine in (None, "none"):
            return {}

        if allow_victory:
            victory_fields = self._parse_victory_names(text)
            if victory_fields:
                return victory_fields

        score_row_pattern = re.compile(r"\b\d{1,2}\s+\d{1,2}\s+\d{1,2}\b")
        blocks = []
        current_block = []
        fallback_lines = []

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                if current_block:
                    blocks.append(current_block)
                    current_block = []
                continue

            score_match = score_row_pattern.search(line)
            name_part = line[: score_match.start()] if score_match else line
            cleaned_line = self._clean_text_line(name_part)
            if (
                cleaned_line
                and reject_lowercase_artifacts
                and self._looks_like_lowercase_ocr_artifact(cleaned_line)
            ):
                cleaned_line = None
            if cleaned_line:
                current_block.append(cleaned_line)
                fallback_lines.append(cleaned_line)

            if score_match and current_block:
                blocks.append(current_block)
                current_block = []

        if current_block:
            blocks.append(current_block)

        athlete_team_fields = self._athlete_team_line_fields(fallback_lines)
        if athlete_team_fields:
            return athlete_team_fields

        if len(blocks) < 2 and len(fallback_lines) >= 2:
            if not allow_two_line_fallback and len(fallback_lines) < 4:
                return {}
            midpoint = len(fallback_lines) // 2
            blocks = [fallback_lines[:midpoint], fallback_lines[midpoint:]]

        fields = {}
        if len(blocks) >= 1 and blocks[0]:
            fields["top_athlete_name"] = blocks[0][0]
        if len(blocks) >= 2 and blocks[1]:
            fields["bottom_athlete_name"] = blocks[1][0]
        return fields

    def _score_timer_readings(self, score_image, timer_image, score, timer):
        score_enabled = self.score_engine not in (None, "none")
        cache = self._cache_attr("_score_timer_cache")
        cache_key = (
            self.score_engine,
            self._image_cache_key(score_image),
            self._image_cache_key(timer_image),
        )
        if cache_key in cache:
            return cache[cache_key]

        score_reading = self.score_reader.read(score) if self.score_reader else None
        timer_reading = self.timer_reader.read(timer) if self.timer_reader else None
        score_fields = score_fields_from_reading(score_reading) if score_enabled else {}
        timer_state = timer_reading.state if timer_reading else None
        timer_value = timer_reading.value if timer_reading else None
        result = (
            score_reading,
            timer_reading,
            score_fields,
            timer_state,
            timer_value,
        )
        cache[cache_key] = result
        return result

    @classmethod
    def _name_region_cache_key(
        cls,
        score_image,
        score,
        name_layout: NameRegionLayout,
    ):
        if score is None or not hasattr(score, "crop") or not hasattr(score, "size"):
            return (name_layout, cls._image_cache_key(score_image))

        boxes = (
            name_layout.column_box,
            *name_layout.line_boxes,
            *name_layout.expanded_row_boxes,
        )
        bounds = (
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        )
        name_region = score.crop(bounds).convert("RGB")
        return (
            score.size,
            name_layout,
            hashlib.blake2b(name_region.tobytes(), digest_size=16).digest(),
        )

    def _cached_name_fields(
        self,
        score_image,
        score,
        name_layout: NameRegionLayout,
    ):
        name_enabled = self.name_engine not in (None, "none")
        if not name_enabled:
            return "", {}

        cache = self._cache_attr("_name_cache")
        cache_key = (
            self.name_engine,
            self._name_region_cache_key(score_image, score, name_layout),
        )
        if cache_key not in cache:
            cache[cache_key] = self._ocr_name_fields(score, name_layout)
        return cache[cache_key]

    def parse_score_timer(
        self, frame_second: int, score_image, timer_image
    ) -> FrameReading:
        return self._parse(frame_second, score_image, timer_image, include_names=False)

    def parse(self, frame_second: int, score_image, timer_image) -> FrameReading:
        return self._parse(frame_second, score_image, timer_image, include_names=True)

    def _parse(
        self,
        frame_second: int,
        score_image,
        timer_image,
        *,
        include_names: bool,
    ) -> FrameReading:
        score = self._image_from_bytes(score_image)
        timer = self._image_from_bytes(timer_image)
        (
            score_reading,
            timer_reading,
            score_fields,
            timer_state,
            timer_value,
        ) = self._score_timer_readings(score_image, timer_image, score, timer)
        scoreboard_text, name_fields = "", {}
        name_enabled = include_names and self.name_engine not in (None, "none")
        if name_enabled:
            score_enabled = self.score_engine not in (None, "none")
            score_layout = score_reading.layout if score_reading is not None else None
            if score_layout is None and not score_enabled:
                score_layout = self.scoreboard_locator.locate(score)
            if score_layout is not None:
                name_layout = _name_regions_from_score_layout(score.size, score_layout)
                scoreboard_text, name_fields = self._cached_name_fields(
                    score_image, score, name_layout
                )
            else:
                scoreboard_text, name_fields = self._ocr_victory_fields(score)
        return FrameReading(
            frame_second=frame_second,
            **score_fields,
            **name_fields,
            timer_state=timer_state,
            timer_value=timer_value,
            profile_id=self.parser_profile,
            score_engine=self.score_engine,
            name_engine=self.name_engine,
            evidence={
                "scoreboard_text": scoreboard_text,
                "score_digits": score_digits_text(score_reading),
                "score_digit_similarities": score_digit_similarities(score_reading),
                "timer_digit_similarities": timer_digit_similarities(timer_reading),
            },
        )


TesseractTextParser = FrameImageTextParser


def score_fields_from_reading(reading: ScoreboardDigitReading | None) -> dict:
    if reading is None:
        return {}
    if reading.digits is None:
        if reading.predictions and not reading.has_layout:
            return {"scoreboard_state": SCOREBOARD_STATE_BLANK}
        return {}
    return {
        "scoreboard_state": SCOREBOARD_STATE_VISIBLE,
        "top_points": reading.digits[0],
        "top_advantages": reading.digits[1],
        "top_penalties": reading.digits[2],
        "bottom_points": reading.digits[3],
        "bottom_advantages": reading.digits[4],
        "bottom_penalties": reading.digits[5],
    }


def score_digits_text(reading: ScoreboardDigitReading | None) -> str:
    if reading is None or reading.digits is None:
        return ""
    digits = "".join(str(digit) for digit in reading.digits)
    return f"{digits[:3]}/{digits[3:]}"


def score_digit_similarities(reading: ScoreboardDigitReading | None) -> list[float]:
    if reading is None:
        return []
    return [round(prediction.similarity, 4) for prediction in reading.predictions]


def timer_digit_similarities(reading: TimerDigitReading | None) -> list[float]:
    if reading is None:
        return []
    return [round(prediction.similarity, 4) for prediction in reading.predictions]


def validate_ocr_engines(score_engine: str, name_engine: str | None):
    if score_engine not in SUPPORTED_SCORE_ENGINES:
        raise RuntimeError(f"unsupported score engine: {score_engine}")
    if score_engine == "fixed_digit":
        _require_fixed_digit_dependencies()

    if name_engine is not None and name_engine not in SUPPORTED_NAME_ENGINES:
        raise RuntimeError(f"unsupported name engine: {name_engine}")
    if name_engine == "tesseract":
        try:
            import pytesseract  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "tesseract name engine requires pytesseract and pillow"
            ) from exc
        if Image is None or np is None or cv2 is None:
            raise RuntimeError(
                "tesseract name engine requires pytesseract, pillow, numpy, and "
                "opencv-python for scoreboard location"
            )
        if not shutil.which("tesseract"):
            raise RuntimeError("tesseract name engine requires the tesseract binary")
    elif name_engine == "paddle":
        try:
            _configure_paddle_runtime()
            import paddleocr  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "paddle name engine requires paddleocr and paddlepaddle"
            ) from exc
        if Image is None or np is None or cv2 is None:
            raise RuntimeError(
                "paddle name engine requires paddleocr, numpy, pillow, and "
                "opencv-python for scoreboard location"
            )


def build_parser(parser_profile: str, score_engine: str, name_engine: str | None):
    if score_engine == "none" and name_engine in (None, "none"):
        return EmptyTextParser()
    return FrameImageTextParser(parser_profile, score_engine, name_engine)

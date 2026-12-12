import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
import math
import time

import cairo
from gi.repository import Gdk, Gtk, Pango, PangoCairo

from ..price_bands import (
    PRICE_BAND_HIGH,
    PRICE_BAND_LOW,
    PRICE_BAND_MEDIUM,
    PRICE_BAND_NEGATIVE,
    get_price_band,
)
from ..price_chart_presentation import (
    find_price_index_by_start,
    get_animation_factors,
    get_composited_overlay_alpha,
    get_day_transition_markers,
    get_flyout_horizontal_position,
    get_price_axis_bounds,
    get_slot_color_stops,
)
from ..price_formatting import format_gbp, format_unit_price_gbp
from ..time_formatting import format_uk_time, format_uk_time_window
from ..uk_time import UK_TIMEZONE
from ..utils import weak_callback
from .adaptive_layout import (
    get_chart_content_width,
    get_chart_height,
    get_time_label_interval,
    is_compact_width,
)


class PriceChartWidget(Gtk.Overlay):
    """
    A custom Gtk.DrawingArea widget for displaying half-hour electricity rates as a line chart.
    This version is optimized to work with pre-processed data for better performance.
    """
    def __init__(self):
        super().__init__()
        self.prices = []
        self.current_price_index = -1
        self.hovered_index = -1
        self.selected_index = -1
        self.compact = False
        # Margins for labels and chart area
        self.margin_left = 45
        self.margin_right = 15
        self.margin_top = 20
        self.margin_bottom = 30
        self.highlight_start_time = None
        self.highlight_end_time = None
        self.highlight_label = None
        self.deadline = None
        self.expanded_plan = False
        self.comparison_start_time = None
        self.comparison_end_time = None
        self.slot_count = 0
        self.slot_energies = []
        self._active_energy_indices = set()
        self.animation_callback_id = None
        self._last_animation_frame_time = None
        self.hover_started_at = None
        self.horizontal_adjustment = None
        self._prices_gbp = []
        self._min_price_index = -1
        self._max_price_index = -1
        self._axis_bounds = (0.0, 0.01)
        self._day_transition_markers = []
        self._layout_signature = None
        self._geometry_cache = None
        self._text_layout_cache = {}
        self._text_style_signature = None

        self.set_size_request(-1, get_chart_height(0))
        self._base_area = Gtk.DrawingArea.new()
        self._base_area.set_hexpand(True)
        self._base_area.set_vexpand(True)
        self._base_area.set_draw_func(weak_callback(self._draw_static_chart))
        self.set_child(self._base_area)

        self._interaction_area = Gtk.DrawingArea.new()
        self._interaction_area.set_hexpand(True)
        self._interaction_area.set_vexpand(True)
        self._interaction_area.set_can_target(False)
        self._interaction_area.set_draw_func(weak_callback(self._draw_interaction_chart))
        self.add_overlay(self._interaction_area)
        self.set_accessible_role(Gtk.AccessibleRole.SLIDER)
        self.set_focusable(True)
        self.set_focus_on_click(True)
        self.connect("destroy", weak_callback(self._on_destroy))
        self.connect("unrealize", weak_callback(self._on_destroy))

        motion_controller = Gtk.EventControllerMotion.new()
        motion_controller.connect('motion', weak_callback(self.on_motion))
        motion_controller.connect('leave', weak_callback(self.on_leave))
        self.add_controller(motion_controller)

        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect("key-pressed", weak_callback(self.on_key_pressed))
        self.add_controller(key_controller)

        click_controller = Gtk.GestureClick.new()
        click_controller.connect('pressed', weak_callback(self.on_click))
        self.add_controller(click_controller)

        self._update_accessible_summary()

    def set_horizontal_adjustment(self, adjustment):
        self.horizontal_adjustment = adjustment
        adjustment.connect("value-changed", weak_callback(self._on_horizontal_adjustment_changed))

    def _on_horizontal_adjustment_changed(self, _adjustment):
        self._queue_interaction_draw()

    def _queue_static_draw(self):
        self._geometry_cache = None
        self._text_layout_cache.clear()
        self._base_area.queue_draw()
        self._interaction_area.queue_draw()

    def _queue_interaction_draw(self):
        self._interaction_area.queue_draw()

    def set_compact_mode(self, compact, width, slot_count=0, *, fit_forecast=False):
        # Leave space for the currency sign and negative rates at the user's text size.
        tick_width, tick_height = self._layout_size(self._create_text_layout(format_gbp(-0.88), scale=0.9))
        margin_left = tick_width + 12
        margin_right = 10 if compact else 15
        margin_top = 16 if compact else 20
        if fit_forecast:
            margin_top += tick_height + 12
        margin_bottom = 26 if compact else 30
        content_width = get_chart_content_width(width, slot_count, fit_forecast=fit_forecast)
        content_height = self._get_scaled_chart_height(width)
        layout_signature = (
            compact,
            slot_count,
            margin_left,
            margin_right,
            margin_top,
            margin_bottom,
            content_width,
            content_height,
        )
        if layout_signature == self._layout_signature:
            return

        self._layout_signature = layout_signature
        self.compact = compact
        self.expanded_plan = fit_forecast
        self.slot_count = slot_count
        self.margin_left = margin_left
        self.margin_right = margin_right
        self.margin_top = margin_top
        self.margin_bottom = margin_bottom
        self.set_size_request(content_width, content_height)
        self._queue_static_draw()

    def set_prices(self, prices, current_index):
        """
        Updates the price data and current price index for the chart.
        Queues a redraw to reflect the new data.
        """
        if prices == self.prices and current_index == self.current_price_index:
            return
        previous_times = [price['valid_from'] for price in self.prices]
        selected_time = (
            self.prices[self.selected_index]['valid_from']
            if 0 <= self.selected_index < len(self.prices)
            else None
        )
        self.prices = prices
        self.current_price_index = current_index
        current_times = [price['valid_from'] for price in self.prices]
        self._offsets = [int((value - current_times[0]).total_seconds() / 1800) for value in current_times]
        self._index_by_offset = {offset: index for index, offset in enumerate(self._offsets)}
        self._span = self._offsets[-1] + 1 if current_times else 0
        self._gradient = None
        self._prices_gbp = [price['price_gbp'] for price in self.prices]
        if self._prices_gbp:
            self._min_price_index = self._prices_gbp.index(min(self._prices_gbp))
            self._max_price_index = self._prices_gbp.index(max(self._prices_gbp))
            self._axis_bounds = get_price_axis_bounds(self._prices_gbp)
        else:
            self._min_price_index = -1
            self._max_price_index = -1
            self._axis_bounds = (0.0, 0.01)
        self._day_transition_markers = get_day_transition_markers(current_times)

        if current_times != previous_times:
            self.selected_index = find_price_index_by_start(self.prices, selected_time)
            self.hovered_index = -1
            self.hover_started_at = None
            self.slot_energies = [0.0] * len(self.prices)
            self._active_energy_indices.clear()
        else:
            self._ensure_slot_energies()
            if self.selected_index >= len(self.prices):
                self.selected_index = -1

        self._update_accessible_summary()
        self._queue_static_draw()

    def set_highlight_range(self, start_time, end_time, label=None, *, deadline=None):
        """
        Sets the time range to highlight on the chart.
        """
        if (start_time, end_time, label, deadline) == (
            self.highlight_start_time, self.highlight_end_time, self.highlight_label, self.deadline
        ):
            return
        self.highlight_start_time = start_time
        self.highlight_end_time = end_time
        self.highlight_label = label
        self.deadline = deadline
        self._update_accessible_summary()
        self._queue_static_draw()

    def set_comparison_range(self, start_time, end_time):
        if (start_time, end_time) == (self.comparison_start_time, self.comparison_end_time):
            return
        self.comparison_start_time = start_time
        self.comparison_end_time = end_time
        self._update_accessible_summary()
        self._queue_static_draw()

    def get_bar_start_x(self, index, content_width=None):
        if not self.prices or index < 0 or index >= len(self.prices):
            return None

        width = self.get_width() if content_width is None else content_width
        if width <= 0:
            return None

        chart_width = width - self.margin_left - self.margin_right
        if chart_width <= 0:
            return None

        return self.margin_left + self._offsets[index] * chart_width / self._span

    def _on_destroy(self, *_args):
        if self.animation_callback_id:
            self.remove_tick_callback(self.animation_callback_id)
            self.animation_callback_id = None
            self._last_animation_frame_time = None

    def _animations_enabled(self):
        settings = Gtk.Settings.get_default()
        return not settings or settings.get_property("gtk-enable-animations")

    def _select_index(self, index):
        if not self.prices:
            return

        index = max(0, min(index, len(self.prices) - 1))
        self.selected_index = index
        self._ensure_slot_energies()
        self.slot_energies[index] = max(self.slot_energies[index], 0.82)
        self._active_energy_indices.add(index)
        self._schedule_animation()
        self._update_accessible_summary()
        self._queue_interaction_draw()

        parent_window = self.get_ancestor(Gtk.Window)
        if parent_window and hasattr(parent_window, 'on_chart_click'):
            parent_window.on_chart_click(self, index)

    def clear_selection(self):
        if 0 <= self.selected_index < len(self.slot_energies) and self.selected_index != self.hovered_index:
            self.slot_energies[self.selected_index] = 0.0
            self._active_energy_indices.discard(self.selected_index)
        self.selected_index = -1
        self._update_accessible_summary()
        self._queue_interaction_draw()

    def _selection_base_index(self):
        if 0 <= self.selected_index < len(self.prices):
            return self.selected_index
        if 0 <= self.hovered_index < len(self.prices):
            return self.hovered_index
        if 0 <= self.current_price_index < len(self.prices):
            return self.current_price_index
        return 0

    def _update_accessible_summary(self):
        properties = [
            Gtk.AccessibleProperty.LABEL,
            Gtk.AccessibleProperty.DESCRIPTION,
            Gtk.AccessibleProperty.ORIENTATION,
        ]
        values = [
            "Future price chart",
            "No price data is loaded.",
            int(Gtk.Orientation.HORIZONTAL),
        ]

        if not self.prices:
            self.update_property(properties, values)
            return

        value_index = self._selection_base_index()
        properties.extend(
            [
                Gtk.AccessibleProperty.VALUE_MIN,
                Gtk.AccessibleProperty.VALUE_MAX,
                Gtk.AccessibleProperty.VALUE_NOW,
                Gtk.AccessibleProperty.VALUE_TEXT,
            ]
        )
        values.extend(
            [
                1.0,
                float(len(self.prices)),
                float(value_index + 1),
                self._build_accessible_slot_summary(value_index),
            ]
        )

        if 0 <= self.selected_index < len(self.prices):
            description = values[-1]
        else:
            description = (
                "Upcoming electricity prices. Use the left and right arrow keys "
                "to review individual half-hour slots."
            )
            if self.highlight_label:
                description += f" Highlighted range: {self.highlight_label}."
            if self.comparison_start_time and self.comparison_end_time:
                comparison_range = format_uk_time_window(
                    self.comparison_start_time,
                    self.comparison_end_time,
                    separator=" to ",
                )
                description += f" Compared range: {comparison_range}."

        if self.deadline:
            description += f" Finish by {format_uk_time(self.deadline)} on {self.deadline.astimezone(UK_TIMEZONE):%a %d %b}."
        values[1] = description
        self.update_property(properties, values)

    def _build_accessible_slot_summary(self, index):
        min_index, max_index = self._get_extreme_indices()
        price_data = self.prices[index]
        date = price_data["valid_from"].astimezone(UK_TIMEZONE).strftime("%a %d %b")
        time_range = date + " " + format_uk_time_window(
            price_data['valid_from'],
            price_data['valid_to'],
            separator=" to ",
        )
        price = price_data['price_gbp']
        reason = self._describe_slot(index, price, min_index, max_index)
        return (
            f"{time_range}, {format_unit_price_gbp(price)}. "
            f"{reason}. Slot {index + 1} of {len(self.prices)}."
        )

    def _get_extreme_indices(self):
        if not self.prices:
            return -1, -1

        return self._min_price_index, self._max_price_index

    def _create_text_layout(self, text, scale=1.0, weight=None, max_width=None):
        font_description = self.get_pango_context().get_font_description()
        style_signature = (
            font_description.to_string() if font_description else None,
            self.get_scale_factor(),
            self.get_direction(),
        )
        if style_signature != self._text_style_signature:
            self._text_layout_cache.clear()
            self._text_style_signature = style_signature

        cache_key = (text, scale, weight, max_width)
        cached_layout = self._text_layout_cache.get(cache_key)
        if cached_layout is not None:
            return cached_layout

        layout = self.create_pango_layout(text)
        attributes = Pango.AttrList()
        # Exactly 1.0 requests Pango's default scale; every other value is explicit.
        if scale != 1.0:  # ruff: ignore[float-equality-comparison]
            attributes.insert(Pango.attr_scale_new(scale))
        if weight is not None:
            attributes.insert(Pango.attr_weight_new(weight))
        layout.set_attributes(attributes)
        if max_width is not None:
            layout.set_width(int(max_width * Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
        self._text_layout_cache[cache_key] = layout
        return layout

    def _layout_size(self, layout):
        _ink_rect, logical_rect = layout.get_pixel_extents()
        return logical_rect.width, logical_rect.height

    def _draw_layout(self, cr, layout, x, y):
        cr.move_to(round(x), round(y))
        PangoCairo.show_layout(cr, layout)

    def _get_scaled_chart_height(self, width):
        base_height = get_chart_height(width)
        sample_layout = self._create_text_layout("00:00", scale=0.9)
        _sample_width, sample_height = self._layout_size(sample_layout)
        return base_height + max(0, sample_height - 14) * 3

    def _ensure_slot_energies(self):
        if len(self.slot_energies) != len(self.prices):
            self.slot_energies = [0.0] * len(self.prices)
            self._active_energy_indices.clear()
        else:
            self._active_energy_indices.intersection_update(range(len(self.prices)))

    def _schedule_animation(self):
        if not self._animations_enabled():
            self.slot_energies = [0.0] * len(self.prices)
            self._active_energy_indices.clear()
            self._queue_interaction_draw()
            return

        if self.animation_callback_id:
            return

        self._last_animation_frame_time = None
        self.animation_callback_id = self.add_tick_callback(self._animation_tick)

    def _animation_tick(self, _widget, frame_clock):
        if not self._animations_enabled():
            self.animation_callback_id = None
            self._schedule_animation()
            return False
        self._ensure_slot_energies()
        keep_animating = False
        frame_time = frame_clock.get_frame_time()
        if self._last_animation_frame_time is None:
            elapsed_frames = 1.0
        else:
            elapsed_seconds = max(
                0.0,
                min(0.05, (frame_time - self._last_animation_frame_time) / 1_000_000),
            )
            elapsed_frames = elapsed_seconds * 60
        self._last_animation_frame_time = frame_time
        rise_factor, decay_factor = get_animation_factors(elapsed_frames)

        active_indices = self._active_energy_indices | {
            index
            for index in (self.hovered_index, self.selected_index)
            if 0 <= index < len(self.slot_energies)
        }
        retained_indices = set()
        target_energies = {}
        for index in active_indices:
            energy = self.slot_energies[index]
            if index == self.hovered_index:
                target = 1.0
            elif index == self.selected_index:
                target = 0.65
            else:
                target = 0.0

            if target > energy:
                energy += (target - energy) * rise_factor
            else:
                energy = target + (energy - target) * decay_factor

            if abs(target - energy) > 0.01:
                keep_animating = True

            self.slot_energies[index] = energy
            target_energies[index] = target
            if energy > 0.001 or target > 0.0:
                retained_indices.add(index)

        self._active_energy_indices = retained_indices

        self._queue_interaction_draw()

        if not keep_animating:
            for index, target in target_energies.items():
                self.slot_energies[index] = target
            self._active_energy_indices = {
                index for index, target in target_energies.items() if target > 0.0
            }
            self.animation_callback_id = None
            self._last_animation_frame_time = None
            return False

        return True

    def _set_hovered_index(self, new_hovered_index):
        if new_hovered_index == self.hovered_index:
            return

        now = time.monotonic()
        previous_index = self.hovered_index
        dwell_seconds = (
            now - self.hover_started_at
            if self.hover_started_at is not None
            else 0.18
        )
        self.hover_started_at = now
        self.hovered_index = new_hovered_index
        self._ensure_slot_energies()

        if 0 <= new_hovered_index < len(self.slot_energies):
            self._active_energy_indices.add(new_hovered_index)
            if previous_index >= 0:
                slot_distance = max(1, abs(new_hovered_index - previous_index))
            else:
                slot_distance = 1
            slots_per_second = slot_distance / max(dwell_seconds, 0.016)
            sweep_strength = min(1.0, max(0.42, slots_per_second / 10.0))
            self.slot_energies[new_hovered_index] = max(
                self.slot_energies[new_hovered_index],
                sweep_strength,
            )

            direction = 1 if previous_index < new_hovered_index else -1
            neighbor_index = new_hovered_index - direction
            if 0 <= neighbor_index < len(self.slot_energies):
                self._active_energy_indices.add(neighbor_index)
                self.slot_energies[neighbor_index] = max(
                    self.slot_energies[neighbor_index],
                    sweep_strength * 0.38,
                )

        self._schedule_animation()
        self._queue_interaction_draw()

    def on_key_pressed(self, _controller, keyval, _keycode, _state):
        if not self.prices:
            return False

        if keyval == Gdk.KEY_Escape and self.selected_index >= 0:
            window = self.get_ancestor(Gtk.Window)
            if self is getattr(window, "plan_price_chart", None):
                window.on_clear_comparison(None)
            else:
                self.clear_selection()
            return True

        base_index = self._selection_base_index()
        if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left, Gdk.KEY_h):
            self._select_index(base_index - 1)
        elif keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right, Gdk.KEY_l):
            self._select_index(base_index + 1)
        elif keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home):
            self._select_index(0)
        elif keyval in (Gdk.KEY_End, Gdk.KEY_KP_End):
            self._select_index(len(self.prices) - 1)
        elif keyval in (Gdk.KEY_Page_Up, Gdk.KEY_KP_Page_Up):
            self._select_index(base_index - 4)
        elif keyval in (Gdk.KEY_Page_Down, Gdk.KEY_KP_Page_Down):
            self._select_index(base_index + 4)
        else:
            return False

        if self.horizontal_adjustment is not None:
            left = self.get_bar_start_x(self.selected_index)
            if left is None:
                return True
            width = (self.get_width() - self.margin_left - self.margin_right) / self._span
            self.horizontal_adjustment.clamp_page(left - 4, left + width + 4)
        return True

    def on_motion(self, controller, x, y):
        """
        Handles mouse motion events to detect hovering over price slots.
        """
        if not self.prices:
            return

        width = self.get_width()
        chart_width = width - self.margin_left - self.margin_right
        if not (self.margin_left <= x <= width - self.margin_right):
            if self.hovered_index != -1:
                self.on_leave(controller)
            return

        chart_x = x - self.margin_left
        bar_width = chart_width / self._span
        new_hovered_index = self._index_by_offset.get(int(chart_x / bar_width), -1)

        if 0 <= new_hovered_index < len(self.prices):
            self._set_hovered_index(new_hovered_index)
        else:
            self.on_leave(controller)

    def on_leave(self, controller):
        """
        Handles mouse leaving the widget area, clearing any hover highlights.
        """
        if self.hovered_index != -1:
            self.hovered_index = -1
            self.hover_started_at = None
            self._schedule_animation()
            self._queue_interaction_draw()

    def on_click(self, gesture, n_press, x, y):
        """
        Handles click events on the chart.
        """
        if not self.prices:
            return

        width = self.get_width()
        chart_width = width - self.margin_left - self.margin_right
        if not (self.margin_left <= x <= width - self.margin_right):
            return

        chart_x = x - self.margin_left
        bar_width = chart_width / self._span
        clicked_index = self._index_by_offset.get(int(chart_x / bar_width), -1)

        if 0 <= clicked_index < len(self.prices):
            self._select_index(clicked_index)

    def _get_chart_geometry(self, width, height):
        if not self.prices:
            return None

        cache_key = (width, height)
        if self._geometry_cache and self._geometry_cache[0] == cache_key:
            return self._geometry_cache[1]

        chart_width = width - self.margin_left - self.margin_right
        chart_height = height - self.margin_top - self.margin_bottom
        display_min_price, display_max_price = self._axis_bounds
        price_range = display_max_price - display_min_price
        chart_zero_y = self.margin_top + chart_height * (display_max_price / price_range)
        slot_width = chart_width / self._span
        origin = self.prices[0]["valid_from"]

        def range_bounds(start, end):
            if not start or not end:
                return None, None
            left = max(0, (start - origin).total_seconds() / 1800)
            right = min(self._span, (end - origin).total_seconds() / 1800)
            if right <= left:
                return None, None
            return self.margin_left + left * slot_width, self.margin_left + right * slot_width

        highlight_x_start, highlight_x_end = range_bounds(self.highlight_start_time, self.highlight_end_time)
        comparison_x_start, comparison_x_end = range_bounds(self.comparison_start_time, self.comparison_end_time)
        deadline_x = None
        if self.expanded_plan and self.deadline:
            # Keep a partial final half-hour at its exact position, even across gaps.
            offset = (self.deadline - origin).total_seconds() / 1800
            if 0 < offset <= self._span:
                deadline_x = self.margin_left + offset * slot_width
        points = []
        slot_bounds = []
        min_index = self._min_price_index
        max_index = self._max_price_index

        for i, price_data in enumerate(self.prices):
            price = price_data['price_gbp']
            bar_x_start = self.margin_left + self._offsets[i] * slot_width
            bar_width = slot_width
            point_x = bar_x_start + bar_width / 2
            point_y = chart_zero_y - (price / price_range) * chart_height
            points.append((point_x, point_y))
            slot_bounds.append((bar_x_start, bar_x_start + bar_width - 1))

        day_transitions = [
            (slot_bounds[index][0], label)
            for index, label in self._day_transition_markers
        ]
        geometry = {
            "chart_width": chart_width,
            "chart_height": chart_height,
            "price_range": price_range,
            "chart_zero_y": chart_zero_y,
            "display_min_price": display_min_price,
            "display_max_price": display_max_price,
            "points": points,
            "slot_bounds": slot_bounds,
            "highlight_x_start": highlight_x_start,
            "highlight_x_end": highlight_x_end,
            "comparison_x_start": comparison_x_start,
            "comparison_x_end": comparison_x_end,
            "day_transitions": day_transitions,
            "deadline_x": deadline_x,
            "min_index": min_index,
            "max_index": max_index,
        }
        self._geometry_cache = (cache_key, geometry)
        return geometry

    def _draw_static_chart(self, _area, cr, width, height):
        geometry = self._get_chart_geometry(width, height)
        if geometry is None:
            return

        chart_width = geometry["chart_width"]
        chart_height = geometry["chart_height"]
        price_range = geometry["price_range"]
        chart_zero_y = geometry["chart_zero_y"]
        points = geometry["points"]
        slot_bounds = geometry["slot_bounds"]
        style_context = self.get_style_context()
        fg_color = style_context.get_color()

        if geometry["deadline_x"] is not None:
            self._draw_deadline(cr, fg_color, geometry["deadline_x"], chart_width, chart_height)

        ideal_step = price_range / 5
        if ideal_step > 0:
            magnitude = 10 ** math.floor(math.log10(ideal_step))
            normalized_step = ideal_step / magnitude
            if normalized_step < 1.6:
                step = magnitude
            elif normalized_step < 3.5:
                step = 2 * magnitude
            elif normalized_step < 7.5:
                step = 5 * magnitude
            else:
                step = 10 * magnitude
        else:
            step = 0.1

        # Never label multiple grid lines with the same rounded pound amount.
        step = max(step, 0.01)
        current_grid_price = math.ceil(geometry["display_min_price"] / step) * step
        while current_grid_price <= geometry["display_max_price"] + 0.0001:
            line_y = chart_zero_y - (current_grid_price / price_range) * chart_height
            is_zero_line = abs(current_grid_price) < max(0.0001, step / 1000)
            line_alpha = 0.2 if is_zero_line else 0.1
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, line_alpha)
            cr.set_line_width(1.25 if is_zero_line else 1.0)
            cr.move_to(self.margin_left, round(line_y) + 0.5)
            cr.line_to(self.margin_left + chart_width, round(line_y) + 0.5)
            cr.stroke()

            label_layout = self._create_text_layout(format_gbp(current_grid_price), scale=0.9)
            label_width, label_height = self._layout_size(label_layout)
            label_alpha = 0.65 if is_zero_line else 0.5
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, label_alpha)
            self._draw_layout(
                cr,
                label_layout,
                self.margin_left - label_width - 5,
                line_y - label_height / 2,
            )
            current_grid_price += step

        price_colors = self._get_price_colors(style_context)
        price_source = self._get_price_source(price_colors, chart_width)
        self._draw_comparison_range(
            cr,
            fg_color,
            geometry["comparison_x_start"],
            geometry["comparison_x_end"],
            chart_height,
        )
        self._draw_highlight_range(
            cr,
            fg_color,
            geometry["highlight_x_start"],
            geometry["highlight_x_end"],
            chart_height,
        )

        # Keep the forecast visible for comparisons, but reserve the colour
        # bands and area fill for time that falls inside the deadline.
        deadline_x = geometry["deadline_x"]
        cr.save()
        if deadline_x is not None:
            cr.save()
            cr.rectangle(deadline_x, 0, width - deadline_x, height)
            cr.clip()
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.45)
            cr.set_line_width(2)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            self._trace_segments(cr, points, chart_width)
            cr.stroke()
            cr.restore()
            cr.rectangle(0, 0, deadline_x, height)
            cr.clip()

        # One silhouette avoids hairline gaps between adjacent slot fills.
        self._draw_price_area_fill(cr, price_source, 0.035, points, chart_zero_y, chart_width)
        if 0 <= self.current_price_index < len(points):
            bar_x_start, bar_x_end = slot_bounds[self.current_price_index]
            self._draw_slot_area_fill(
                cr,
                price_source,
                get_composited_overlay_alpha(0.035, 0.075),
                points,
                self.current_price_index,
                bar_x_start,
                bar_x_end + 1,
                chart_zero_y,
            )

        if len(points) > 1:
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)

            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.18)
            cr.set_line_width(4.6 if not self.compact else 4.0)
            self._trace_segments(cr, points, chart_width)
            cr.stroke_preserve()
            cr.set_line_width(2.6 if not self.compact else 2.25)
            cr.set_source(price_source)
            cr.stroke()
        cr.restore()

        if 0 <= self.current_price_index < len(points):
            current_x, _current_y = points[self.current_price_index]
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.26)
            cr.set_line_width(1.0)
            cr.move_to(round(current_x) + 0.5, self.margin_top)
            cr.line_to(round(current_x) + 0.5, self.margin_top + chart_height)
            cr.stroke()

        highlight_bounds = self._draw_highlight_label(
            cr,
            fg_color,
            geometry["highlight_x_start"],
            geometry["highlight_x_end"],
            width,
        )

        for day_transition_x, day_label in geometry["day_transitions"]:
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.2)
            cr.set_line_width(1.0)
            cr.set_dash([4.0, 4.0])
            cr.move_to(day_transition_x, self.margin_top)
            cr.line_to(day_transition_x, self.margin_top + chart_height + 5)
            cr.stroke()
            cr.set_dash([])  # Reset dash

            # Day label
            day_layout = self._create_text_layout(day_label, scale=0.9)
            day_width, _ = self._layout_size(day_layout)
            day_x = min(day_transition_x + 5, width - day_width - 5)
            day_y = self.margin_top + 4
            if highlight_bounds:
                left, right, bottom = highlight_bounds
                if day_x < right + 4 and day_x + day_width > left - 4:
                    day_y = bottom + 4
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.5)
            self._draw_layout(cr, day_layout, day_x, day_y)

        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.5)
        time_label_scale = 0.82 if is_compact_width(width) else 0.9
        label_interval = get_time_label_interval(width, len(self.prices))
        for i in range(0, len(self.prices), label_interval):
            if i < len(self.prices):
                time_str = format_uk_time(self.prices[i]['valid_from'])
                time_layout = self._create_text_layout(time_str, scale=time_label_scale)
                time_width, time_height = self._layout_size(time_layout)
                bar_x_center = self.margin_left + ((self._offsets[i] + 0.5) * chart_width) / self._span
                text_x = min(round(bar_x_center - time_width / 2), width - time_width - 4)
                text_y = height - time_height - 4
                self._draw_layout(cr, time_layout, text_x, text_y)

    def _draw_interaction_chart(self, _area, cr, width, height):
        geometry = self._get_chart_geometry(width, height)
        if geometry is None:
            return

        points = geometry["points"]
        slot_bounds = geometry["slot_bounds"]
        chart_height = geometry["chart_height"]
        chart_zero_y = geometry["chart_zero_y"]
        style_context = self.get_style_context()
        fg_color = style_context.get_color()
        price_colors = self._get_price_colors(style_context)
        price_source = self._get_price_source(price_colors, geometry["chart_width"])
        animations_enabled = self._animations_enabled()

        active_indices = self._active_energy_indices | {
            index
            for index in (self.hovered_index, self.selected_index)
            if 0 <= index < len(self.prices)
        }
        for index in sorted(active_indices):
            if animations_enabled:
                energy = self.slot_energies[index] if index < len(self.slot_energies) else 0.0
            else:
                energy = 1.0 if index == self.hovered_index else 0.65 if index == self.selected_index else 0.0
            if energy <= 0.001:
                continue

            bar_x_start, bar_x_end = slot_bounds[index]
            bar_width = bar_x_end - bar_x_start + 1
            if index in (self.hovered_index, self.selected_index):
                self._draw_active_slot_wash(
                    cr,
                    fg_color,
                    energy,
                    bar_x_start + 0.5,
                    bar_x_start + max(1, bar_width - 1),
                    chart_height,
                )

            base_alpha = 0.075 if index == self.current_price_index else 0.035
            target_alpha = max(base_alpha, 0.035 + (0.12 * energy))
            overlay_alpha = get_composited_overlay_alpha(base_alpha, target_alpha)
            self._draw_slot_area_fill(
                cr,
                price_source,
                overlay_alpha,
                points,
                index,
                bar_x_start,
                bar_x_end + 1,
                chart_zero_y,
            )

        min_index = geometry["min_index"]
        max_index = geometry["max_index"]
        for feature_index, feature_label in ((min_index, "Minimum"), (max_index, "Peak")):
            if feature_index >= len(points) or feature_index == self.current_price_index:
                continue
            if feature_label == "Peak" and min_index == max_index:
                continue
            active = feature_index in (self.hovered_index, self.selected_index)
            if not active and geometry["deadline_x"] is not None and points[feature_index][0] >= geometry["deadline_x"]:
                continue
            self._draw_feature_blob(
                cr,
                price_colors,
                points[feature_index][0],
                points[feature_index][1],
                self.prices[feature_index]['price_gbp'],
                active,
            )

        if 0 <= self.current_price_index < len(points):
            current_x, current_y = points[self.current_price_index]
            self._draw_feature_blob(
                cr,
                price_colors,
                current_x,
                current_y,
                self.prices[self.current_price_index]['price_gbp'],
                True,
                radius=4.4,
            )

        active_index = self.hovered_index if self.hovered_index != -1 else self.selected_index
        if 0 <= active_index < len(points):
            self._draw_slot_flyout(
                cr,
                fg_color,
                active_index,
                points[active_index],
                min_index,
                max_index,
                width,
            )

    def _draw_deadline(self, cr, fg_color, x, chart_width, chart_height):
        right = self.margin_left + chart_width
        label = self._create_text_layout(f"Finish by {format_uk_time(self.deadline)}", scale=0.9)
        width, height = self._layout_size(label)
        label_x = max(self.margin_left, min(x - width / 2, right - width))
        cr.save()
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.7)
        self._draw_layout(cr, label, label_x, 10)
        cr.set_line_width(1)
        cr.set_dash([5, 4])
        cr.move_to(round(x) + 0.5, 14 + height)
        cr.line_to(round(x) + 0.5, self.margin_top + chart_height)
        cr.stroke()
        cr.restore()

    def _draw_highlight_label(self, cr, fg_color, highlight_x_start, highlight_x_end, width):
        if not self.highlight_label or highlight_x_start is None or highlight_x_end is None:
            return

        cr.save()
        label_layout = self._create_text_layout(self.highlight_label, scale=0.9)
        text_width, text_height = self._layout_size(label_layout)
        padding_x = 6
        padding_y = 3
        label_width = text_width + padding_x * 2
        label_height = text_height + padding_y * 2
        highlight_center = highlight_x_start + (highlight_x_end - highlight_x_start) / 2
        label_x = max(
            self.margin_left,
            min(
                highlight_center - label_width / 2,
                width - self.margin_right - label_width,
            ),
        )
        label_y = self.margin_top + 6

        self._rounded_rectangle(cr, label_x, label_y, label_width, label_height, 7)
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.76)
        cr.fill()
        luminance = 0.2126 * fg_color.red + 0.7152 * fg_color.green + 0.0722 * fg_color.blue
        text_color = 0 if luminance > 0.5 else 1
        cr.set_source_rgba(text_color, text_color, text_color, 0.95)
        self._draw_layout(cr, label_layout, label_x + padding_x, label_y + padding_y)
        cr.restore()
        return label_x, label_x + label_width, label_y + label_height

    def _draw_highlight_range(self, cr, fg_color, highlight_x_start, highlight_x_end, chart_height):
        if highlight_x_start is None or highlight_x_end is None:
            return

        range_x = highlight_x_start
        range_width = max(1, highlight_x_end - highlight_x_start)
        range_y = self.margin_top + 2
        range_height = max(1, chart_height - 4)

        cr.save()
        self._rounded_rectangle(cr, range_x, range_y, range_width, range_height, 9)
        cr.set_source_rgba(0.92, 0.70, 0.14, 0.10)
        cr.fill_preserve()
        cr.set_source_rgba(0.92, 0.70, 0.14, 0.22)
        cr.set_line_width(1.0)
        cr.stroke()

        cr.set_source_rgba(0.92, 0.70, 0.14, 0.48)
        cr.set_line_width(1.2)
        for boundary_x in (highlight_x_start, highlight_x_end):
            cr.move_to(round(boundary_x) + 0.5, self.margin_top + 4)
            cr.line_to(round(boundary_x) + 0.5, self.margin_top + chart_height - 4)
            cr.stroke()

        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.07)
        cr.move_to(highlight_x_start, self.margin_top + chart_height - 1.5)
        cr.line_to(highlight_x_end, self.margin_top + chart_height - 1.5)
        cr.set_line_width(1.0)
        cr.stroke()
        cr.restore()

    def _draw_comparison_range(self, cr, fg_color, range_start, range_end, chart_height):
        if range_start is None or range_end is None:
            return

        range_y = self.margin_top + 4
        range_height = max(1, chart_height - 8)
        range_width = max(1, range_end - range_start)

        cr.save()
        self._rounded_rectangle(cr, range_start, range_y, range_width, range_height, 8)
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.06)
        cr.fill_preserve()
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.46)
        cr.set_line_width(1.4)
        cr.set_dash([5.0, 3.0])
        cr.stroke()
        cr.restore()

    def _draw_active_slot_wash(self, cr, fg_color, energy, left_x, right_x, chart_height):
        """Draw interaction state across the plot without changing price-area semantics."""
        if energy <= 0.001:
            return

        cr.save()
        cr.rectangle(
            left_x,
            self.margin_top + 2,
            max(1, right_x - left_x),
            max(1, chart_height - 4),
        )
        alpha = 0.025 + 0.045 * energy
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, alpha)
        cr.fill()
        cr.restore()

    def _trace_segments(self, cr, points, chart_width, zero_y=None):
        half = chart_width / self._span / 2
        for i, (x, y) in enumerate(points):
            if self._offsets[i] - 1 not in self._index_by_offset:
                segment_left = x - half
                cr.move_to(segment_left, y)
            cr.line_to(x, y)
            if self._offsets[i] + 1 not in self._index_by_offset:
                cr.line_to(x + half, y)
                if zero_y is not None:
                    cr.line_to(x + half, zero_y)
                    cr.line_to(segment_left, zero_y)
                    cr.close_path()

    def _draw_price_area_fill(self, cr, price_source, alpha, points, zero_y, chart_width):
        cr.save()
        self._trace_segments(cr, points, chart_width, zero_y)
        cr.clip()
        self._paint_price_area(cr, price_source, alpha, zero_y)
        cr.restore()

    def _paint_price_area(self, cr, price_source, alpha, zero_y):
        # Share the horizontal colour source with the stroke; fade only opacity
        # vertically, including below zero when electricity prices are negative.
        _left, top, _right, bottom = cr.clip_extents()
        top = min(top, zero_y)
        bottom = max(bottom, zero_y, top + 1)
        fade = cairo.LinearGradient(0, top, 0, bottom)
        fade.add_color_stop_rgba(0, 0, 0, 0, alpha)
        fade.add_color_stop_rgba((zero_y - top) / (bottom - top), 0, 0, 0, alpha * 0.42)
        fade.add_color_stop_rgba(1, 0, 0, 0, alpha)
        cr.set_source(price_source)
        cr.mask(fade)

    def _draw_slot_area_fill(self, cr, price_source, alpha, points, index, left_x, right_x, zero_y):
        if alpha <= 0.001 or not points or not (0 <= index < len(points)):
            return

        left_y = self._interpolated_slot_edge_y(points, index, "left")
        center_x, center_y = points[index]
        right_y = self._interpolated_slot_edge_y(points, index, "right")
        if max(abs(zero_y - left_y), abs(zero_y - center_y), abs(zero_y - right_y)) <= 0.5:
            return

        cr.save()
        cr.move_to(left_x, left_y)
        cr.line_to(center_x, center_y)
        cr.line_to(right_x, right_y)
        cr.line_to(right_x, zero_y)
        cr.line_to(left_x, zero_y)
        cr.close_path()
        cr.clip()

        self._paint_price_area(cr, price_source, alpha, zero_y)
        cr.restore()

    def _interpolated_slot_edge_y(self, points, index, edge):
        _x, current_y = points[index]
        if edge == "left":
            if self._offsets[index] - 1 not in self._index_by_offset:
                return current_y
            _previous_x, previous_y = points[index - 1]
            return (previous_y + current_y) / 2

        if self._offsets[index] + 1 not in self._index_by_offset:
            return current_y
        _next_x, next_y = points[index + 1]
        return (current_y + next_y) / 2

    def _get_price_colors(self, style_context):
        colors = {}
        for price_band, color_name, fallback in (
            (PRICE_BAND_NEGATIVE, "blue_4", (0.2, 0.4, 0.8)),
            (PRICE_BAND_LOW, "green_4", (0.2, 0.8, 0.2)),
            (PRICE_BAND_MEDIUM, "orange_3", (1.0, 0.6, 0.0)),
            (PRICE_BAND_HIGH, "red_4", (0.8, 0.2, 0.2)),
        ):
            success, color = style_context.lookup_color(color_name)
            colors[price_band] = (color.red, color.green, color.blue) if success else fallback
        return colors

    def _get_price_color(self, price_colors, price):
        return price_colors[get_price_band(price)]

    def _get_price_source(self, price_colors, chart_width):
        key = (self.margin_left, chart_width, price_colors)
        if self._gradient and self._gradient[0] == key:
            return self._gradient[1]
        source = cairo.LinearGradient(self.margin_left, 0, self.margin_left + chart_width, 0)
        slot_colors = []
        for offset, price in zip(self._offsets, self.prices, strict=True):
            color = self._get_price_color(price_colors, price["price_gbp"])
            slot_colors.extend([color] * (offset + 1 - len(slot_colors)))
        for offset, color in get_slot_color_stops(slot_colors, chart_width / self._span):
            source.add_color_stop_rgb(offset, *color)
        self._gradient = key, source
        return source

    def _draw_feature_blob(self, cr, price_colors, x, y, price, active=False, radius=5.8):
        base_color = self._get_price_color(price_colors, price)
        blob_radius = radius + (1.4 if active else 0.0)

        cr.save()
        cr.arc(x, y, blob_radius + 5.0, 0, math.tau)
        cr.set_source_rgba(base_color[0], base_color[1], base_color[2], 0.14 if active else 0.09)
        cr.fill()

        cr.arc(x, y, blob_radius, 0, math.tau)
        cr.set_source_rgba(base_color[0], base_color[1], base_color[2], 0.94)
        cr.fill_preserve()

        fg_color = self.get_style_context().get_color()
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.35)
        cr.set_line_width(1.4)
        cr.stroke()
        cr.restore()

    def _draw_slot_flyout(
        self,
        cr,
        fg_color,
        index,
        point,
        min_index,
        max_index,
        width,
    ):
        price_data = self.prices[index]
        date = price_data["valid_from"].astimezone(UK_TIMEZONE).strftime("%a %d %b")
        time_range = date + " " + format_uk_time_window(
            price_data['valid_from'],
            price_data['valid_to'],
            separator=" - ",
        )
        price = price_data['price_gbp']
        reason = self._describe_slot(index, price, min_index, max_index)
        lines = [
            time_range,
            format_unit_price_gbp(price),
            reason,
        ]

        cr.save()
        line_specs = (
            (lines[0], 1.0, Pango.Weight.BOLD),
            (lines[1], 1.0, None),
            (lines[2], 0.9, None),
        )
        line_layouts = [
            self._create_text_layout(line, scale=scale, weight=weight)
            for line, scale, weight in line_specs
        ]
        line_metrics = [self._layout_size(layout) for layout in line_layouts]
        padding_x = 9
        padding_y = 7
        line_gap = 3
        viewport_left, viewport_right = self._get_visible_horizontal_bounds(width)
        max_line_width = max(1, int(viewport_right - viewport_left) - 16 - padding_x * 2)
        natural_width = max(line_width for line_width, _ in line_metrics)
        flyout_width = min(natural_width, max_line_width) + padding_x * 2
        if natural_width > max_line_width:
            line_layouts = [
                self._create_text_layout(line, scale=scale, weight=weight, max_width=max_line_width)
                for line, scale, weight in line_specs
            ]
            line_metrics = [self._layout_size(layout) for layout in line_layouts]
        text_height = sum(line_height for _line_width, line_height in line_metrics) + line_gap * (len(lines) - 1)
        flyout_height = text_height + padding_y * 2 + 2
        point_x, point_y = point

        flyout_x = get_flyout_horizontal_position(
            point_x,
            flyout_width,
            viewport_left,
            viewport_right,
        )

        preferred_y = point_y - flyout_height - 12
        if preferred_y < self.margin_top + 4:
            flyout_y = point_y + 12
        else:
            flyout_y = preferred_y
        flyout_y = max(self.margin_top + 4, flyout_y)

        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.32)
        cr.set_line_width(1.0)
        cr.move_to(point_x, point_y)
        anchor_x = flyout_x if point_x < flyout_x else flyout_x + flyout_width
        anchor_y = min(max(point_y, flyout_y + 10), flyout_y + flyout_height - 10)
        cr.line_to(anchor_x, anchor_y)
        cr.stroke()

        self._rounded_rectangle(cr, flyout_x, flyout_y, flyout_width, flyout_height, 7)
        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.82)
        cr.fill()

        luminance = 0.2126 * fg_color.red + 0.7152 * fg_color.green + 0.0722 * fg_color.blue
        text_color = 0 if luminance > 0.5 else 1
        muted_alpha = 0.72
        text_y = flyout_y + padding_y
        for line_index, (layout, (_line_width, line_height)) in enumerate(
            zip(line_layouts, line_metrics, strict=True)
        ):
            alpha = 0.96 if line_index != 2 else muted_alpha
            cr.set_source_rgba(text_color, text_color, text_color, alpha)
            self._draw_layout(cr, layout, flyout_x + padding_x, text_y)
            text_y += line_height + line_gap

        cr.restore()

    def _get_visible_horizontal_bounds(self, width):
        if self.horizontal_adjustment is None:
            return self.margin_left, width - self.margin_right

        viewport_left = max(0, self.horizontal_adjustment.get_value())
        viewport_width = self.horizontal_adjustment.get_page_size()
        if viewport_width <= 0:
            return self.margin_left, width - self.margin_right

        content_left = self.margin_left
        content_right = width - self.margin_right
        viewport_right = viewport_left + viewport_width
        viewport_left = max(content_left, min(viewport_left, content_right))
        viewport_right = min(content_right, viewport_right)
        return viewport_left, max(viewport_left, viewport_right)

    def _describe_slot(self, index, price, min_index, max_index):
        in_highlight = False
        in_comparison = False
        valid_from = self.prices[index]['valid_from']
        if self.highlight_start_time and self.highlight_end_time:
            in_highlight = self.highlight_start_time < self.prices[index]["valid_to"] and valid_from < self.highlight_end_time
        if self.comparison_start_time and self.comparison_end_time:
            in_comparison = self.comparison_start_time < self.prices[index]["valid_to"] and valid_from < self.comparison_end_time

        if index == self.current_price_index:
            if in_highlight:
                return self.highlight_label or "Current cheapest slot"
            return "Current slot"
        if self.deadline and valid_from >= self.deadline:
            return "After the finish deadline"
        if min_index == max_index and index == min_index:
            return "Flat visible price"
        if index == min_index:
            if in_highlight:
                return "Minimum in cheapest window"
            return "Minimum visible price"
        if index == max_index:
            if in_highlight:
                return "Peak in cheapest window"
            return "Peak visible price"
        if in_highlight:
            return self.highlight_label or "Cheapest window"
        if in_comparison:
            return "Selected comparison window"
        return f"{get_price_band(price).title()} price"

    def _rounded_rectangle(self, cr, x, y, width, height, radius):
        radius = min(radius, width / 2, height / 2)
        cr.new_sub_path()
        cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
        cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
        cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
        cr.arc(x + radius, y + radius, radius, math.pi, math.pi * 1.5)
        cr.close_path()

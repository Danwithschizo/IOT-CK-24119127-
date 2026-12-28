import random
import sys
from collections import deque
from datetime import datetime
from pathlib import Path

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets, uic


BASE_DIR = Path(__file__).resolve().parent
UI_FILE = BASE_DIR / "bms_ui.ui"
QSS_FILE = BASE_DIR / "styles.qss"

MODE_IDLE = "Nghỉ (Idle)"
MODE_DISCHARGE = "Đang xả (Discharging)"
MODE_CHARGE = "Đang sạc (Charging)"

CELL_COUNT = 4
CHART_WINDOW_SEC = 60.0
SIM_INTERVAL_MS = 500
IMBALANCE_DELTA_V = 0.15
BALANCE_STEP_V = 0.015
BALANCE_TOLERANCE_V = 0.002

FAN_ON_TEMP_C = 45.0
FAN_OFF_TEMP_C = 40.0
HEATER_ON_TEMP_C = 10.0
HEATER_OFF_TEMP_C = 15.0
BUZZER_LOW_SOC = 20.0


class BMSSimulatorWindow(QtWidgets.QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        uic.loadUi(str(UI_FILE), self)

        # Trạng thái mô phỏng khối pin 4S
        self.soc: float = float(self.pb_soc.value())
        self.cell_offsets: list[float] = [0.0] * CELL_COUNT
        self.force_overvolt: bool = False
        self.relay_tripped: bool = False
        self.last_fault_reason: str = ""
        self.is_balancing_active: bool = False

        # Trạng thái 3 thiết bị ngoại vi (Actuators)
        self.fan_on: bool = False
        self.heater_on: bool = False
        self.buzzer_on: bool = False

        # Gom nhóm widget hiển thị 4 cell
        self.cell_bars: list[QtWidgets.QProgressBar] = [
            self.pb_cell_1,
            self.pb_cell_2,
            self.pb_cell_3,
            self.pb_cell_4,
        ]
        self.cell_labels: list[QtWidgets.QLabel] = [
            self.lbl_cell_1,
            self.lbl_cell_2,
            self.lbl_cell_3,
            self.lbl_cell_4,
        ]

        # Bộ đệm dữ liệu biểu đồ thời gian thực (trượt 60 giây)
        self.elapsed_sec: float = 0.0
        self.chart_time: deque[float] = deque()
        self.chart_voltage: deque[float] = deque()
        self.chart_current: deque[float] = deque()
        self.chart_temp: deque[float] = deque()

        self._load_stylesheet()
        self._setup_controls()
        self._setup_table()
        self._setup_charts()
        self._setup_actuators()
        self._connect_signals()

        # Cập nhật giao diện ban đầu và ghi log khởi động
        cell_voltages = self._compute_cell_voltages()
        self._update_cell_widgets(cell_voltages)
        self.lbl_voltage.setText(f"{sum(cell_voltages):.2f} V")
        self._apply_relay_visuals(
            tripped=False,
            reason="Hệ thống hoạt động bình thường - Tất cả 4 cell và thông số an toàn",
        )
        self._update_soc_bar()
        self._log_event("KHỞI ĐỘNG", "Hệ thống BMS Simulator 4S (12.0V - 16.8V) sẵn sàng hoạt động.")

        # QTimer chu kỳ 500 ms
        self.sim_timer = QtCore.QTimer(self)
        self.sim_timer.setInterval(SIM_INTERVAL_MS)
        self.sim_timer.timeout.connect(self._simulation_step)
        self.sim_timer.start()

    def _load_stylesheet(self) -> None:
        if QSS_FILE.exists():
            self.setStyleSheet(QSS_FILE.read_text(encoding="utf-8"))

    def _setup_controls(self) -> None:
        self.cb_mode.clear()
        self.cb_mode.addItems([MODE_IDLE, MODE_DISCHARGE, MODE_CHARGE])
        self.cb_mode.setCurrentText(MODE_IDLE)

        self.lbl_current_val.setText(f"{self.slider_current.value()} A")
        self.lbl_temp_val.setText(f"{self.slider_temp.value()} °C")

    def _setup_table(self) -> None:
        self.table_log.setColumnCount(3)
        self.table_log.setHorizontalHeaderLabels(["Thời gian", "Trạng thái", "Chi tiết"])
        header = self.table_log.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table_log.verticalHeader().setVisible(False)

    def _setup_charts(self) -> None:
        pg.setConfigOptions(antialias=True)

        axis_pen = pg.mkPen(color="#475569", width=1)
        text_color = "#CBD5E1"
        bg_color = "#0F172A"

        # --- Đồ thị 1: Tổng điện áp khối 4S (trục Y trái) & Dòng điện (trục Y phải) ---
        self.plot_vi = pg.PlotWidget()
        self.plot_vi.setBackground(bg_color)
        self.plot_vi.showGrid(x=True, y=True, alpha=0.2)
        self.plot_vi.setMouseEnabled(x=False, y=False)
        self.plot_vi.hideButtons()

        vi_item = self.plot_vi.getPlotItem()
        vi_item.showAxis("right")
        vi_item.setLabel("bottom", "Thời gian", units="s", color=text_color)
        vi_item.setLabel("left", "Điện áp khối 4S", units="V", color="#38BDF8")
        vi_item.setLabel("right", "Dòng điện", units="A", color="#F59E0B")

        for side in ("bottom", "left", "right"):
            axis = vi_item.getAxis(side)
            axis.setPen(axis_pen)
            axis.setTextPen(text_color)

        vi_item.getAxis("left").setTextPen("#38BDF8")
        vi_item.getAxis("right").setTextPen("#F59E0B")
        vi_item.setYRange(10.0, 18.5, padding=0.04)
        vi_item.setXRange(0.0, CHART_WINDOW_SEC, padding=0.02)

        # ViewBox phụ cho trục Y phải (Dòng điện)
        self.vb_current = pg.ViewBox()
        self.vb_current.setMouseEnabled(x=False, y=False)
        vi_item.scene().addItem(self.vb_current)
        vi_item.getAxis("right").linkToView(self.vb_current)
        self.vb_current.setXLink(vi_item)
        self.vb_current.setYRange(0.0, 65.0, padding=0.05)

        self.curve_voltage = vi_item.plot(
            [],
            [],
            pen=pg.mkPen(color="#38BDF8", width=2.4),
            name="Điện áp 4S (V)",
        )
        self.curve_current = pg.PlotCurveItem(
            [],
            [],
            pen=pg.mkPen(color="#F59E0B", width=2.4),
        )
        self.vb_current.addItem(self.curve_current)

        # Đường ngưỡng quá áp quy đổi khối 4S tham chiếu trên đồ thị điện áp
        self.line_max_volt = pg.InfiniteLine(
            pos=self.set_max_volt.value() * CELL_COUNT,
            angle=0,
            pen=pg.mkPen(color="#A855F7", width=1.2, style=QtCore.Qt.PenStyle.DashLine),
        )
        vi_item.addItem(self.line_max_volt)

        legend_vi = vi_item.addLegend(offset=(10, 10))
        legend_vi.setBrush(pg.mkBrush(15, 23, 42, 200))
        legend_vi.setPen(pg.mkPen("#334155"))
        legend_vi.addItem(self.curve_current, "Dòng điện (A)")

        vi_item.vb.sigResized.connect(self._sync_vi_views)
        self.layout_chart_vi.addWidget(self.plot_vi)

        # --- Đồ thị 2: Nhiệt độ (°C) ---
        self.plot_temp = pg.PlotWidget()
        self.plot_temp.setBackground(bg_color)
        self.plot_temp.showGrid(x=True, y=True, alpha=0.2)
        self.plot_temp.setMouseEnabled(x=False, y=False)
        self.plot_temp.hideButtons()

        temp_item = self.plot_temp.getPlotItem()
        temp_item.setLabel("bottom", "Thời gian", units="s", color=text_color)
        temp_item.setLabel("left", "Nhiệt độ", units="°C", color="#F43F5E")

        for side in ("bottom", "left"):
            axis = temp_item.getAxis(side)
            axis.setPen(axis_pen)
            axis.setTextPen(text_color)

        temp_item.getAxis("left").setTextPen("#F43F5E")
        temp_item.setYRange(0.0, 100.0, padding=0.05)
        temp_item.setXRange(0.0, CHART_WINDOW_SEC, padding=0.02)

        self.curve_temp = temp_item.plot(
            [],
            [],
            pen=pg.mkPen(color="#F43F5E", width=2.4),
            fillLevel=0.0,
            brush=pg.mkBrush(244, 63, 94, 35),
            name="Nhiệt độ (°C)",
        )

        # Đường ngưỡng quá nhiệt tham chiếu
        self.line_max_temp = pg.InfiniteLine(
            pos=self.set_max_temp.value(),
            angle=0,
            pen=pg.mkPen(color="#EF4444", width=1.2, style=QtCore.Qt.PenStyle.DashLine),
        )
        temp_item.addItem(self.line_max_temp)

        legend_temp = temp_item.addLegend(offset=(10, 10))
        legend_temp.setBrush(pg.mkBrush(15, 23, 42, 200))
        legend_temp.setPen(pg.mkPen("#334155"))

        self.layout_chart_temp.addWidget(self.plot_temp)

    def _sync_vi_views(self) -> None:
        vi_item = self.plot_vi.getPlotItem()
        self.vb_current.setGeometry(vi_item.vb.sceneBoundingRect())
        self.vb_current.linkedViewChanged(vi_item.vb, self.vb_current.XAxis)

    def _append_chart_data(self, pack_voltage: float, current: float, temp: float) -> None:
        t_now = self.elapsed_sec
        self.elapsed_sec += SIM_INTERVAL_MS / 1000.0

        self.chart_time.append(t_now)
        self.chart_voltage.append(pack_voltage)
        self.chart_current.append(current)
        self.chart_temp.append(temp)

        # Trượt cửa sổ dữ liệu trong 60 giây gần nhất
        cutoff = t_now - CHART_WINDOW_SEC
        while self.chart_time and self.chart_time[0] < cutoff:
            self.chart_time.popleft()
            self.chart_voltage.popleft()
            self.chart_current.popleft()
            self.chart_temp.popleft()

        times = list(self.chart_time)
        self.curve_voltage.setData(times, list(self.chart_voltage))
        self.curve_current.setData(times, list(self.chart_current))
        self.curve_temp.setData(times, list(self.chart_temp))

        if t_now <= CHART_WINDOW_SEC:
            x_min, x_max = 0.0, CHART_WINDOW_SEC
        else:
            x_min, x_max = t_now - CHART_WINDOW_SEC, t_now

        self.plot_vi.setXRange(x_min, x_max, padding=0.02)
        self.plot_temp.setXRange(x_min, x_max, padding=0.02)
        self._sync_vi_views()

    def _clear_charts(self) -> None:
        self.elapsed_sec = 0.0
        self.chart_time.clear()
        self.chart_voltage.clear()
        self.chart_current.clear()
        self.chart_temp.clear()

        self.curve_voltage.setData([], [])
        self.curve_current.setData([], [])
        self.curve_temp.setData([], [])

        self.plot_vi.setXRange(0.0, CHART_WINDOW_SEC, padding=0.02)
        self.plot_temp.setXRange(0.0, CHART_WINDOW_SEC, padding=0.02)
        self._sync_vi_views()
        self._log_event("BIỂU ĐỒ", "Đã xóa dữ liệu và đặt lại các đường vẽ thời gian thực.")

    def _connect_signals(self) -> None:
        self.slider_current.valueChanged.connect(
            lambda v: self.lbl_current_val.setText(f"{v} A")
        )
        self.slider_temp.valueChanged.connect(
            lambda v: self.lbl_temp_val.setText(f"{v} °C")
        )
        self.cb_mode.currentTextChanged.connect(self._on_mode_changed)

        self.btn_normal.clicked.connect(self._apply_scenario_normal)
        self.btn_fault_short.clicked.connect(self._apply_scenario_short)
        self.btn_fault_overtemp.clicked.connect(self._apply_scenario_overtemp)
        self.btn_fault_overvolt.clicked.connect(self._apply_scenario_overvolt)
        self.btn_imbalance.clicked.connect(self._apply_cell_imbalance)
        self.chk_balancing.toggled.connect(self._on_balancing_toggled)
        self.btn_reset_relay.clicked.connect(self._handle_reset_relay)
        self.btn_clear_charts.clicked.connect(self._clear_charts)

        self.chk_auto_devices.toggled.connect(self._on_auto_devices_toggled)
        self.btn_fan.clicked.connect(lambda checked: self._on_manual_actuator("fan", checked))
        self.btn_heater.clicked.connect(lambda checked: self._on_manual_actuator("heater", checked))
        self.btn_buzzer.clicked.connect(lambda checked: self._on_manual_actuator("buzzer", checked))

        self.set_max_volt.valueChanged.connect(
            lambda v: self.line_max_volt.setValue(v * CELL_COUNT)
        )
        self.set_max_temp.valueChanged.connect(self.line_max_temp.setValue)
        self.tab_main.currentChanged.connect(lambda _: self._sync_vi_views())

    def _on_mode_changed(self, mode: str) -> None:
        # Nếu rời khỏi chế độ sạc thì tắt cờ ép quá áp sạc
        if mode != MODE_CHARGE and self.force_overvolt:
            self.force_overvolt = False

    def _on_balancing_toggled(self, checked: bool) -> None:
        if not checked and self.is_balancing_active:
            self.is_balancing_active = False
            self._log_event("CÂN BẰNG CELL", "Đã tạm dừng chế độ cân bằng cell.")

    def _setup_actuators(self) -> None:
        self._apply_actuator_mode(self.chk_auto_devices.isChecked(), log_change=False)
        for device in ("fan", "heater", "buzzer"):
            self._update_actuator_widget(device, False)

    def _apply_actuator_mode(self, auto_mode: bool, log_change: bool = True) -> None:
        manual_enabled = not auto_mode
        self.btn_fan.setEnabled(manual_enabled)
        self.btn_heater.setEnabled(manual_enabled)
        self.btn_buzzer.setEnabled(manual_enabled)
        if log_change:
            mode_label = "Tự động (Auto)" if auto_mode else "Thủ công (Manual)"
            self._log_event("THIẾT BỊ", f"Chuyển điều khiển thiết bị ngoại vi sang chế độ {mode_label}.")
        if auto_mode:
            self._evaluate_auto_actuators(float(self.slider_temp.value()))

    def _on_auto_devices_toggled(self, checked: bool) -> None:
        self._apply_actuator_mode(checked, log_change=True)

    def _on_manual_actuator(self, device: str, checked: bool) -> None:
        if self.chk_auto_devices.isChecked():
            return
        self._set_actuator_state(device, checked, "Thủ công")

    def _update_actuator_widget(self, device: str, is_on: bool) -> None:
        mapping = {
            "fan": (self.lbl_fan_status, self.btn_fan),
            "heater": (self.lbl_heater_status, self.btn_heater),
            "buzzer": (self.lbl_buzzer_status, self.btn_buzzer),
        }
        status_lbl, toggle_btn = mapping[device]

        status_lbl.setText("ĐANG BẬT" if is_on else "TẮT")
        status_lbl.setProperty("state", "on" if is_on else "off")
        self._repolish(status_lbl)

        toggle_btn.blockSignals(True)
        toggle_btn.setChecked(is_on)
        toggle_btn.setText("BẬT" if is_on else "TẮT")
        toggle_btn.blockSignals(False)

    def _set_actuator_state(self, device: str, new_state: bool, reason: str) -> None:
        attr_map = {
            "fan": ("fan_on", "Quạt tản nhiệt"),
            "heater": ("heater_on", "Bộ sưởi pin"),
            "buzzer": ("buzzer_on", "Còi báo động"),
        }
        attr_name, display_name = attr_map[device]
        old_state: bool = getattr(self, attr_name)
        if new_state == old_state:
            return

        setattr(self, attr_name, new_state)
        self._update_actuator_widget(device, new_state)
        action_text = "BẬT" if new_state else "TẮT"
        self._log_event("THIẾT BỊ", f"{display_name}: {action_text} ({reason}).")

    def _evaluate_auto_actuators(self, sim_temp: float) -> None:
        if not self.chk_auto_devices.isChecked():
            return

        # 1. Quạt tản nhiệt: Bật khi >= 45°C, Tắt khi <= 40°C
        if sim_temp >= FAN_ON_TEMP_C:
            self._set_actuator_state(
                "fan",
                True,
                f"Tự động — Nhiệt độ {sim_temp:.0f} °C ≥ {FAN_ON_TEMP_C:.0f} °C",
            )
        elif sim_temp <= FAN_OFF_TEMP_C:
            self._set_actuator_state(
                "fan",
                False,
                f"Tự động — Nhiệt độ {sim_temp:.0f} °C ≤ {FAN_OFF_TEMP_C:.0f} °C",
            )

        # 2. Bộ sưởi pin: Bật khi <= 10°C, Tắt khi >= 15°C
        if sim_temp <= HEATER_ON_TEMP_C:
            self._set_actuator_state(
                "heater",
                True,
                f"Tự động — Nhiệt độ {sim_temp:.0f} °C ≤ {HEATER_ON_TEMP_C:.0f} °C",
            )
        elif sim_temp >= HEATER_OFF_TEMP_C:
            self._set_actuator_state(
                "heater",
                False,
                f"Tự động — Nhiệt độ {sim_temp:.0f} °C ≥ {HEATER_OFF_TEMP_C:.0f} °C",
            )

        # 3. Còi báo động: Bật khi rơ-le đang NGẮT hoặc SoC <= 20%
        low_soc = self.soc <= BUZZER_LOW_SOC
        if self.relay_tripped or low_soc:
            reasons: list[str] = []
            if self.relay_tripped:
                reasons.append("Rơ-le NGẮT")
            if low_soc:
                reasons.append(f"SoC {self.soc:.1f}% ≤ {BUZZER_LOW_SOC:.0f}%")
            self._set_actuator_state("buzzer", True, f"Tự động — {' & '.join(reasons)}")
        else:
            self._set_actuator_state("buzzer", False, "Tự động — Rơ-le ĐÓNG & SoC > 20%")

    def _apply_cell_imbalance(self) -> None:
        self.force_overvolt = False
        idx = random.randint(0, CELL_COUNT - 1)
        delta = random.choice([-IMBALANCE_DELTA_V, IMBALANCE_DELTA_V])
        self.cell_offsets = [0.0] * CELL_COUNT
        self.cell_offsets[idx] = delta
        self.is_balancing_active = False

        cell_voltages = self._compute_cell_voltages()
        self._update_cell_widgets(cell_voltages)
        self.lbl_voltage.setText(f"{sum(cell_voltages):.2f} V")
        self._log_event(
            "LỆCH ÁP CELL",
            f"Giả lập lệch áp: Cell {idx + 1} chênh lệch {delta:+.2f} V (điện áp: {cell_voltages[idx]:.3f} V).",
        )

    def _apply_scenario_normal(self) -> None:
        self.force_overvolt = False
        self.cell_offsets = [0.0] * CELL_COUNT
        self.is_balancing_active = False
        self.slider_current.setValue(10)
        self.slider_temp.setValue(30)
        self.cb_mode.setCurrentText(MODE_DISCHARGE)
        if self.soc <= 10.0:
            self.soc = 75.0
            self._update_soc_bar()
        cell_voltages = self._compute_cell_voltages()
        self._update_cell_widgets(cell_voltages)
        self.lbl_voltage.setText(f"{sum(cell_voltages):.2f} V")
        self._log_event(
            "KỊCH BẢN",
            "Chuyển tham số về trạng thái Bình thường (4 cell cân bằng, 10 A, 30 °C, Đang xả).",
        )

    def _apply_scenario_short(self) -> None:
        self.force_overvolt = False
        self.cb_mode.setCurrentText(MODE_DISCHARGE)
        self.slider_current.setValue(55)
        self.slider_temp.setValue(35)
        self._log_event("GIẢ LẬP LỖI", "Kích hoạt kịch bản Ngắn mạch: Dòng điện 55 A.")

    def _apply_scenario_overtemp(self) -> None:
        self.force_overvolt = False
        self.slider_temp.setValue(75)
        self._log_event("GIẢ LẬP LỖI", "Kích hoạt kịch bản Quá nhiệt: Nhiệt độ 75 °C.")

    def _apply_scenario_overvolt(self) -> None:
        self.cb_mode.setCurrentText(MODE_CHARGE)
        self.force_overvolt = True
        self._log_event("GIẢ LẬP LỖI", "Kích hoạt kịch bản Quá áp sạc: Cell 1 ép lên 4.45 V.")

    def _compute_cell_voltages(self) -> list[float]:
        base_v = 3.0 + (self.soc / 100.0) * 1.2
        voltages = [base_v + offset for offset in self.cell_offsets]
        if self.force_overvolt:
            voltages[0] = 4.45
        return voltages

    def _step_cell_balancing(self) -> None:
        if not self.chk_balancing.isChecked() or self.force_overvolt:
            return

        voltages = self._compute_cell_voltages()
        v_min = min(voltages)
        v_max = max(voltages)
        v_diff = v_max - v_min

        if v_diff <= BALANCE_TOLERANCE_V:
            if self.is_balancing_active:
                self.is_balancing_active = False
                self._log_event(
                    "CÂN BẰNG CELL",
                    f"Hoàn tất cân bằng 4 cell ở mức {voltages[0]:.3f} V (ΔV = 0.000 V).",
                )
            return

        if not self.is_balancing_active:
            self.is_balancing_active = True
            self._log_event(
                "CÂN BẰNG CELL",
                f"Bắt đầu cân bằng 4 cell (ΔV = {v_diff:.3f} V | Min: {v_min:.3f} V, Max: {v_max:.3f} V).",
            )

        # Cân bằng từng bước về mức điện áp trung bình của 4 cell
        avg_offset = sum(self.cell_offsets) / CELL_COUNT
        for i in range(CELL_COUNT):
            diff = avg_offset - self.cell_offsets[i]
            if abs(diff) <= BALANCE_STEP_V:
                self.cell_offsets[i] = avg_offset
            else:
                self.cell_offsets[i] += BALANCE_STEP_V if diff > 0 else -BALANCE_STEP_V

        # Kiểm tra xem đã cân bằng hoàn toàn sau nhịp này chưa
        new_voltages = self._compute_cell_voltages()
        new_diff = max(new_voltages) - min(new_voltages)
        if new_diff <= BALANCE_TOLERANCE_V:
            # Gộp phần offset đồng đều vào SoC (giới hạn 0..100%) và đưa offset về 0
            target_v = sum(new_voltages) / CELL_COUNT
            self.soc = max(0.0, min(100.0, ((target_v - 3.0) / 1.2) * 100.0))
            self.cell_offsets = [0.0] * CELL_COUNT
            self.is_balancing_active = False
            final_v = self._compute_cell_voltages()[0]
            self._log_event(
                "CÂN BẰNG CELL",
                f"Hoàn tất cân bằng 4 cell — các cell đồng đều ở {final_v:.3f} V (ΔV = 0.000 V).",
            )

    def _evaluate_faults(
        self,
        mode: str,
        current: float,
        temp: float,
        cell_voltages: list[float],
    ) -> list[str]:
        max_current = self.set_max_current.value()
        max_temp = self.set_max_temp.value()
        max_volt = self.set_max_volt.value()
        min_volt = self.set_min_volt.value()

        faults: list[str] = []
        if current > max_current:
            faults.append(f"Quá dòng ({current:.1f} A > {max_current:.1f} A)")
        if temp > max_temp:
            faults.append(f"Quá nhiệt ({temp:.1f} °C > {max_temp:.1f} °C)")

        overvolt_cells = [
            f"Cell {i + 1}: {v:.2f} V"
            for i, v in enumerate(cell_voltages)
            if v > max_volt
        ]
        if overvolt_cells:
            faults.append(f"Quá áp cell ({', '.join(overvolt_cells)} > {max_volt:.2f} V)")

        undervolt_cells = [
            f"Cell {i + 1}: {v:.2f} V"
            for i, v in enumerate(cell_voltages)
            if (v < min_volt) or (mode == MODE_DISCHARGE and v <= min_volt)
        ]
        if undervolt_cells:
            op = "≤" if mode == MODE_DISCHARGE else "<"
            faults.append(f"Thấp áp cell ({', '.join(undervolt_cells)} {op} {min_volt:.2f} V)")

        return faults

    def _repolish(self, widget: QtWidgets.QWidget) -> None:
        style = widget.style()
        if style is not None:
            style.unpolish(widget)
            style.polish(widget)
        widget.update()

    def _update_cell_widgets(self, cell_voltages: list[float]) -> None:
        max_volt = self.set_max_volt.value()
        min_volt = self.set_min_volt.value()
        mode = self.cb_mode.currentText()
        avg_v = sum(cell_voltages) / CELL_COUNT
        v_diff = max(cell_voltages) - min(cell_voltages)

        for i, v in enumerate(cell_voltages):
            bar = self.cell_bars[i]
            lbl = self.cell_labels[i]

            bar_val = max(300, min(420, int(round(v * 100))))
            bar.setValue(bar_val)
            lbl.setText(f"{v:.3f} V")

            is_fault = (v > max_volt) or (v < min_volt) or (mode == MODE_DISCHARGE and v <= min_volt)
            is_off_avg = abs(v - avg_v) > BALANCE_TOLERANCE_V

            if is_fault:
                state = "fault"
            elif self.is_balancing_active and is_off_avg:
                state = "balancing"
            elif v_diff > BALANCE_TOLERANCE_V and is_off_avg:
                state = "imbalanced"
            else:
                state = "normal"

            if bar.property("state") != state:
                bar.setProperty("state", state)
                self._repolish(bar)
            if lbl.property("state") != state:
                lbl.setProperty("state", state)
                self._repolish(lbl)

        # Cập nhật nhãn trạng thái cân bằng
        if self.is_balancing_active:
            bal_text = f"Chênh lệch ΔV: {v_diff:.3f} V — Đang cân bằng..."
            bal_state = "balancing"
        elif v_diff > BALANCE_TOLERANCE_V:
            bal_text = f"Chênh lệch ΔV: {v_diff:.3f} V (Lệch áp)"
            bal_state = "imbalanced"
        else:
            bal_text = f"Chênh lệch ΔV: {v_diff:.3f} V (Cân bằng)"
            bal_state = "normal"

        self.lbl_balance_status.setText(bal_text)
        if self.lbl_balance_status.property("state") != bal_state:
            self.lbl_balance_status.setProperty("state", bal_state)
            self._repolish(self.lbl_balance_status)

    def _apply_relay_visuals(self, tripped: bool, reason: str, ready_to_reset: bool = False) -> None:
        if tripped:
            self.lbl_relay_status.setText("RƠ-LE: NGẮT (TRIPPED)")
            self.lbl_relay_status.setProperty("state", "tripped")
            self.lbl_fault_reason.setText(reason)
            self.lbl_fault_reason.setProperty("state", "ready" if ready_to_reset else "fault")
        else:
            self.lbl_relay_status.setText("RƠ-LE: ĐÓNG (NORMAL)")
            self.lbl_relay_status.setProperty("state", "normal")
            self.lbl_fault_reason.setText(reason)
            self.lbl_fault_reason.setProperty("state", "normal")

        self._repolish(self.lbl_relay_status)
        self._repolish(self.lbl_fault_reason)

    def _update_soc_bar(self) -> None:
        soc_int = max(0, min(100, int(round(self.soc))))
        self.pb_soc.setValue(soc_int)

        if soc_int > 50:
            level = "high"
        elif soc_int >= 21:
            level = "medium"
        else:
            level = "low"

        if self.pb_soc.property("level") != level:
            self.pb_soc.setProperty("level", level)
            self._repolish(self.pb_soc)

    def _log_event(self, status: str, detail: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.table_log.insertRow(0)

        item_time = QtWidgets.QTableWidgetItem(timestamp)
        item_status = QtWidgets.QTableWidgetItem(status)
        item_detail = QtWidgets.QTableWidgetItem(detail)

        item_time.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        item_status.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)

        status_colors = {
            "NGẮT BẢO VỆ": QtGui.QColor("#EF4444"),
            "RESET THẤT BẠI": QtGui.QColor("#F97316"),
            "RESET THÀNH CÔNG": QtGui.QColor("#10B981"),
            "GIẢ LẬP LỖI": QtGui.QColor("#F59E0B"),
            "LỆCH ÁP CELL": QtGui.QColor("#FBBF24"),
            "CÂN BẰNG CELL": QtGui.QColor("#38BDF8"),
            "THIẾT BỊ": QtGui.QColor("#2DD4BF"),
            "KỊCH BẢN": QtGui.QColor("#38BDF8"),
            "KHỞI ĐỘNG": QtGui.QColor("#A78BFA"),
            "BIỂU ĐỒ": QtGui.QColor("#22D3EE"),
        }
        color = status_colors.get(status, QtGui.QColor("#E2E8F0"))
        item_status.setForeground(QtGui.QBrush(color))
        font = item_status.font()
        font.setBold(True)
        item_status.setFont(font)

        self.table_log.setItem(0, 0, item_time)
        self.table_log.setItem(0, 1, item_status)
        self.table_log.setItem(0, 2, item_detail)

        # Giới hạn tối đa 200 dòng lịch sử
        if self.table_log.rowCount() > 200:
            self.table_log.removeRow(200)

    def _simulation_step(self) -> None:
        mode = self.cb_mode.currentText()
        sim_current = float(self.slider_current.value())
        sim_temp = float(self.slider_temp.value())

        # Bước cân bằng cell nội bộ (nếu bật Balancing)
        self._step_cell_balancing()

        cell_voltages = self._compute_cell_voltages()
        pack_voltage = sum(cell_voltages)
        faults = self._evaluate_faults(mode, sim_current, sim_temp, cell_voltages)

        # Nếu có vi phạm -> Kích hoạt ngay Latch Protection
        if faults:
            reason_str = "; ".join(faults)
            if not self.relay_tripped:
                self.relay_tripped = True
                self.last_fault_reason = reason_str
                self._log_event("NGẮT BẢO VỆ", f"Rơ-le ngắt tức thì do: {reason_str}")
            elif reason_str != self.last_fault_reason:
                self.last_fault_reason = reason_str
                self._log_event("NGẮT BẢO VỆ", f"Cập nhật nguyên nhân lỗi: {reason_str}")

        if self.relay_tripped:
            # Khi rơ-le đang ngắt: dòng thực và công suất thực = 0 W, giữ nguyên SoC
            self.lbl_voltage.setText(f"{pack_voltage:.2f} V")
            self.lbl_power.setText("0.00 W")
            if faults:
                self._apply_relay_visuals(
                    tripped=True,
                    reason=f"Nguyên nhân ngắt: {'; '.join(faults)}",
                    ready_to_reset=False,
                )
            else:
                self._apply_relay_visuals(
                    tripped=True,
                    reason=(
                        f"Đã khóa bảo vệ ({self.last_fault_reason}). "
                        "Thông số đã an toàn — nhấn 'Reset Rơ-le Bảo vệ' để đóng lại."
                    ),
                    ready_to_reset=True,
                )
            self._update_soc_bar()
            self._update_cell_widgets(cell_voltages)
            self._evaluate_auto_actuators(sim_temp)
            self._append_chart_data(pack_voltage=pack_voltage, current=0.0, temp=sim_temp)
            self.statusbar.showMessage(
                f"4S: {pack_voltage:.2f} V | Chế độ: {mode} | Dòng giả lập: {sim_current:.0f} A | "
                f"Nhiệt độ: {sim_temp:.0f} °C | Rơ-le: NGẮT (0.00 W)"
            )
            return

        # Rơ-le đang đóng -> cập nhật SoC theo chế độ
        step_delta = (sim_current / 60.0) * 1.5
        if mode == MODE_DISCHARGE and sim_current > 0:
            self.soc = max(0.0, self.soc - step_delta)
        elif mode == MODE_CHARGE and sim_current > 0:
            self.soc = min(100.0, self.soc + step_delta)

        # Tính lại điện áp 4 cell sau khi cập nhật SoC và kiểm tra lại ngưỡng từng cell
        cell_voltages = self._compute_cell_voltages()
        pack_voltage = sum(cell_voltages)
        post_faults = self._evaluate_faults(mode, sim_current, sim_temp, cell_voltages)
        if post_faults:
            reason_str = "; ".join(post_faults)
            self.relay_tripped = True
            self.last_fault_reason = reason_str
            self._log_event("NGẮT BẢO VỆ", f"Rơ-le ngắt tức thì do: {reason_str}")
            self.lbl_voltage.setText(f"{pack_voltage:.2f} V")
            self.lbl_power.setText("0.00 W")
            self._apply_relay_visuals(
                tripped=True,
                reason=f"Nguyên nhân ngắt: {reason_str}",
                ready_to_reset=False,
            )
            self._update_soc_bar()
            self._update_cell_widgets(cell_voltages)
            self._evaluate_auto_actuators(sim_temp)
            self._append_chart_data(pack_voltage=pack_voltage, current=0.0, temp=sim_temp)
            self.statusbar.showMessage(
                f"4S: {pack_voltage:.2f} V | Chế độ: {mode} | Dòng thực: 0.0 A | "
                f"Nhiệt độ: {sim_temp:.0f} °C | Rơ-le: NGẮT (0.00 W)"
            )
            return

        # Tính công suất thực của khối 4S
        if mode == MODE_IDLE:
            real_current = 0.0
            power = 0.0
            power_text = "0.00 W"
        elif mode == MODE_DISCHARGE:
            real_current = sim_current
            power = pack_voltage * real_current
            power_text = f"{power:.2f} W (Xả)"
        else:
            real_current = sim_current
            power = pack_voltage * real_current
            power_text = f"{power:.2f} W (Sạc)"

        self.lbl_voltage.setText(f"{pack_voltage:.2f} V")
        self.lbl_power.setText(power_text)
        self._apply_relay_visuals(
            tripped=False,
            reason="Hệ thống hoạt động bình thường - Tất cả 4 cell và thông số an toàn",
        )
        self._update_soc_bar()
        self._update_cell_widgets(cell_voltages)
        self._evaluate_auto_actuators(sim_temp)
        self._append_chart_data(pack_voltage=pack_voltage, current=real_current, temp=sim_temp)
        self.statusbar.showMessage(
            f"4S: {pack_voltage:.2f} V | Chế độ: {mode} | Dòng thực: {real_current:.1f} A | "
            f"Nhiệt độ: {sim_temp:.0f} °C | SoC: {self.soc:.1f}% | Rơ-le: ĐÓNG"
        )

    def _handle_reset_relay(self) -> None:
        if not self.relay_tripped:
            self._log_event("THÔNG BÁO", "Rơ-le đang ở trạng thái ĐÓNG (Bình thường).")
            return

        mode = self.cb_mode.currentText()
        sim_current = float(self.slider_current.value())
        sim_temp = float(self.slider_temp.value())
        cell_voltages = self._compute_cell_voltages()
        faults = self._evaluate_faults(mode, sim_current, sim_temp, cell_voltages)

        if faults:
            reason_str = "; ".join(faults)
            self._apply_relay_visuals(
                tripped=True,
                reason=f"Không thể Reset — Vẫn còn vi phạm: {reason_str}",
                ready_to_reset=False,
            )
            self._log_event("RESET THẤT BẠI", f"Từ chối đóng rơ-le vì vẫn còn lỗi: {reason_str}")
            return

        self.relay_tripped = False
        self.last_fault_reason = ""
        self._apply_relay_visuals(
            tripped=False,
            reason="Đã đóng lại rơ-le - Hệ thống trở lại hoạt động bình thường",
        )
        self._log_event("RESET THÀNH CÔNG", "Toàn bộ 4 cell và thông số an toàn — Đã đóng lại rơ-le bảo vệ.")
        self._simulation_step()


def main() -> int:
    app = QtWidgets.QApplication(sys.argv)
    window = BMSSimulatorWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

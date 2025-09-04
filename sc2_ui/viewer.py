import os
import traceback
from dataclasses import dataclass
from typing import List, Optional, Tuple, Dict

from PySide6.QtCore import Qt, QThread, Signal, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
	QDialog,
	QVBoxLayout,
	QHBoxLayout,
	QProgressBar,
	QPushButton,
	QTableWidget,
	QTableWidgetItem,
	QHeaderView,
	QLabel,
)

try:
	import sc2reader  # type: ignore
except Exception:
	sc2reader = None  # type: ignore


@dataclass
class BuildEvent:
	second: int
	player: str
	description: str
	type: str  # Unit/Building/Upgrade


@dataclass
class ActionEvent:
	second: int
	player: str
	description: str
	action_type: str  # Ability/Selection/Camera etc


@dataclass
class SuspiciousEvent:
	second: int
	player: str
	description: str
	reason: str


class ReplayEventWorker(QThread):
	finished_ok = Signal(list, list, int, dict, list)
	error = Signal(str)

	def __init__(self, file_path: str):
		super().__init__()
		self.file_path = file_path

	def _safe(self, v) -> Optional[str]:
		if v is None:
			return None
		try:
			if isinstance(v, bytes):
				return v.decode('utf-8', errors='ignore')
			return str(v)
		except Exception:
			return str(v)

	def run(self):  # type: ignore[override]
		try:
			build_events: List[BuildEvent] = []
			action_events: List[ActionEvent] = []
			suspicious_events: List[SuspiciousEvent] = []
			total_seconds = 0
			player_colors: Dict[str, QColor] = {}

			if sc2reader is None:
				raise RuntimeError("需要 sc2reader 才能查看回放细节")

			replay = sc2reader.load_replay(self.file_path, load_level=4)
			try:
				total_seconds = int(getattr(replay, 'game_length', None).total_seconds())
			except Exception:
				total_seconds = 0

			# 预分配颜色（确定性）
			names = []
			for p in getattr(replay, 'players', []) or []:
				if getattr(p, 'name', None):
					names.append(str(p.name))
			palette = [QColor('#f4cccc'), QColor('#c9daf8'), QColor('#d9ead3'), QColor('#fff2cc'), QColor('#ead1dc'), QColor('#d0e0e3'), QColor('#fce5cd'), QColor('#d5a6bd')]
			for i, n in enumerate(names):
				player_colors[n] = palette[i % len(palette)]

			# 基于追踪事件维护单位最后位置与所属
			unit_pos: Dict[int, Tuple[float, float, int]] = {}
			unit_owner: Dict[int, str] = {}
			player_units: Dict[str, set] = {n: set() for n in names}

			for e in getattr(replay, 'tracker_events', []) or []:
				ename = getattr(e, 'name', '')
				sec = int(getattr(e, 'second', 0))
				# Unit born/init/died -> 记录位置与归属
				if ename in ('UnitBornEvent', 'UnitInitEvent'):
					unit = getattr(e, 'unit', None)
					ux = getattr(e, 'x', None)
					uy = getattr(e, 'y', None)
					if unit is not None and ux is not None and uy is not None:
						unit_pos[unit.id] = (float(ux), float(uy), sec)
						owner_name = self._safe(getattr(getattr(unit, 'owner', None), 'name', None))
						if owner_name:
							unit_owner[unit.id] = owner_name
							player_units.setdefault(owner_name, set()).add(unit.id)
				elif ename == 'UnitDiedEvent':
					unit = getattr(e, 'unit', None)
					if unit is not None:
						unit_pos.pop(unit.id, None)
						owner = unit_owner.pop(unit.id, None)
						if owner and owner in player_units:
							player_units[owner].discard(unit.id)
				elif ename == 'UnitPositionsEvent':
					# 批量位置更新
					for pu in getattr(e, 'positions', []) or []:
						try:
							uid = int(pu[0]); ux = float(pu[1]); uy = float(pu[2])
							unit_pos[uid] = (ux, uy, sec)
						except Exception:
							continue

			# 解析玩家事件
			for e in replay.events:
				sec = getattr(e, 'second', None)
				if sec is None:
					continue
				sec = int(sec)
				pname = None
				p = getattr(e, 'player', None)
				if p is not None and getattr(p, 'name', None):
					pname = str(p.name)

				name = getattr(e, 'name', '')
				# Build related events
				if name in ('UnitBornEvent', 'UnitInitEvent', 'UnitDoneEvent'):
					unit_name = getattr(e, 'unit_type_name', None) or getattr(getattr(e, 'unit', None), 'name', None)
					unit_name = self._safe(unit_name) or '单位'
					etype = 'Unit'
					if name in ('UnitInitEvent', 'UnitDoneEvent'):
						etype = 'Building'
					if pname:
						build_events.append(BuildEvent(sec, pname, f"{unit_name}", etype))
				elif name == 'UpgradeCompleteEvent':
					upg = self._safe(getattr(e, 'upgrade_type_name', None)) or '升级'
					if pname:
						build_events.append(BuildEvent(sec, pname, f"{upg}", 'Upgrade'))

				# Player actions (abilities)
				ability_name = getattr(e, 'ability_name', None)
				if ability_name and pname:
					action_events.append(ActionEvent(sec, pname, self._safe(ability_name) or '能力', 'Ability'))
				# Selection/Camera etc
				if name in ('SelectionEvent', 'SetToHotkeyEvent', 'GetFromHotkeyEvent') and pname:
					action_events.append(ActionEvent(sec, pname, name, 'Control'))

				# 可疑检测：对敌方单位的目标型操作，但附近无己方单位，疑似越视野
				if pname and name in ('TargetUnitCommandEvent', 'AbilityTargetUnitEvent', 'RightClickEvent'):
					target = getattr(e, 'target_unit', None) or getattr(e, 'target', None)
					try:
						uid = getattr(target, 'id', None) if target is not None else None
						owner = self._safe(getattr(getattr(target, 'owner', None), 'name', None)) if target is not None else None
					except Exception:
						uid = None
						owner = None
					if uid is not None and owner and owner != pname:
						pos = unit_pos.get(uid)
						if pos is not None:
							x, y, tpos = pos
							# 查找己方单位在最近N秒内是否靠近
							N = 10
							R2 = 12 * 12
							seen = False
							for u_my in player_units.get(pname, set()):
								pinfo = unit_pos.get(u_my)
								if pinfo is None:
									continue
								x2, y2, t2 = pinfo
								if abs(t2 - sec) <= N:
									dx = x2 - x; dy = y2 - y
									if dx * dx + dy * dy <= R2:
										seen = True
										break
							if not seen:
								desc = self._safe(getattr(e, 'ability_name', None)) or name
								unit_name = self._safe(getattr(getattr(e, 'target_unit', None), 'name', None)) or '敌方单位'
								suspicious_events.append(SuspiciousEvent(sec, pname, f"对{unit_name}执行:{desc}", "疑似越视野目标操作"))

			# 排序
			build_events.sort(key=lambda x: x.second)
			action_events.sort(key=lambda x: x.second)
			suspicious_events.sort(key=lambda x: x.second)

			self.finished_ok.emit(build_events, action_events, total_seconds, player_colors, suspicious_events)
		except Exception as e:
			traceback.print_exc()
			self.error.emit(str(e))


class ReplayViewerDialog(QDialog):
	def __init__(self, file_path: str, parent=None):
		super().__init__(parent)
		self.file_path = file_path
		self.setWindowTitle(f"回放查看 - {os.path.basename(file_path)}")
		self.resize(1100, 780)

		self.progress = QProgressBar()
		self.progress.setRange(0, 100)
		self.label_time = QLabel("00:00 / 00:00")
		self.btn_toggle = QPushButton("暂停")

		self.table_build = QTableWidget(0, 3)
		self.table_build.setHorizontalHeaderLabels(["时间", "玩家", "事件"])
		self.table_build.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
		self.table_build.verticalHeader().setVisible(False)

		self.table_actions = QTableWidget(0, 4)
		self.table_actions.setHorizontalHeaderLabels(["时间", "玩家", "操作", "类型"])
		self.table_actions.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
		self.table_actions.verticalHeader().setVisible(False)

		self.table_susp = QTableWidget(0, 3)
		self.table_susp.setHorizontalHeaderLabels(["时间", "玩家", "可疑原因"])
		self.table_susp.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
		self.table_susp.verticalHeader().setVisible(False)

		layout = QVBoxLayout(self)
		ctrl = QHBoxLayout()
		ctrl.addWidget(self.progress, 1)
		ctrl.addWidget(self.label_time)
		ctrl.addWidget(self.btn_toggle)
		layout.addLayout(ctrl)
		layout.addWidget(QLabel("建造顺序"))
		layout.addWidget(self.table_build, 1)
		layout.addWidget(QLabel("玩家操作"))
		layout.addWidget(self.table_actions, 1)
		layout.addWidget(QLabel("可疑操作（红色标记）"))
		layout.addWidget(self.table_susp, 1)

		self.btn_toggle.clicked.connect(self.toggle_play)

		self._build_events: List[BuildEvent] = []
		self._action_events: List[ActionEvent] = []
		self._suspicious_events: List[SuspiciousEvent] = []
		self._player_colors: Dict[str, QColor] = {}
		self._total_seconds: int = 0
		self._cur_seconds: float = 0.0
		self._i_build = 0
		self._i_action = 0

		self.timer = QTimer(self)
		self.timer.setInterval(200)
		self.timer.timeout.connect(self._tick)

		self.worker = ReplayEventWorker(self.file_path)
		self.worker.finished_ok.connect(self._on_parsed)
		self.worker.error.connect(self._on_error)
		self.worker.start()

	def toggle_play(self):
		if self.timer.isActive():
			self.timer.stop()
			self.btn_toggle.setText("播放")
		else:
			self.timer.start()
			self.btn_toggle.setText("暂停")

	def _on_parsed(self, build_events: List[BuildEvent], action_events: List[ActionEvent], total_seconds: int, player_colors: Dict[str, QColor], suspicious_events: List[SuspiciousEvent]):
		self._build_events = build_events
		self._action_events = action_events
		self._suspicious_events = suspicious_events
		self._total_seconds = max(total_seconds, (build_events[-1].second if build_events else 0), (action_events[-1].second if action_events else 0))
		self._player_colors = player_colors
		self._cur_seconds = 0.0
		self._i_build = 0
		self._i_action = 0

		# 填充可疑表
		for ev in self._suspicious_events:
			row = self.table_susp.rowCount()
			self.table_susp.insertRow(row)
			items = [
				QTableWidgetItem(self._fmt_time(ev.second)),
				QTableWidgetItem(ev.player),
				QTableWidgetItem(ev.reason + " - " + ev.description),
			]
			for it in items:
				it.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
				it.setBackground(QColor('#ffcccc'))
				self.table_susp.setItem(row, items.index(it), it)

		self._update_time_label()
		self.progress.setValue(0)
		self.timer.start()

	def _on_error(self, msg: str):
		self.label_time.setText(f"解析失败: {msg}")
		self.btn_toggle.setEnabled(False)

	def _fmt_time(self, sec: int) -> str:
		return f"{sec // 60:02d}:{sec % 60:02d}"

	def _update_time_label(self):
		cur = int(self._cur_seconds)
		total = max(1, int(self._total_seconds))
		self.label_time.setText(f"{self._fmt_time(cur)} / {self._fmt_time(total)}")
		self.progress.setValue(int(cur * 100 / total))

	def _append_build_row(self, ev: BuildEvent):
		row = self.table_build.rowCount()
		self.table_build.insertRow(row)
		items = [
			QTableWidgetItem(self._fmt_time(ev.second)),
			QTableWidgetItem(ev.player),
			QTableWidgetItem(ev.description),
		]
		for it in items:
			it.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
			it.setBackground(self._player_colors.get(ev.player, QColor('#ffffff')))
			self.table_build.setItem(row, items.index(it), it)

	def _append_action_row(self, ev: ActionEvent):
		row = self.table_actions.rowCount()
		self.table_actions.insertRow(row)
		items = [
			QTableWidgetItem(self._fmt_time(ev.second)),
			QTableWidgetItem(ev.player),
			QTableWidgetItem(ev.description),
			QTableWidgetItem(ev.action_type),
		]
		for it in items:
			it.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
			it.setBackground(self._player_colors.get(ev.player, QColor('#ffffff')))
			self.table_actions.setItem(row, items.index(it), it)

	def _tick(self):
		self._cur_seconds += 0.2
		cur = int(self._cur_seconds)
		while self._i_build < len(self._build_events) and self._build_events[self._i_build].second <= cur:
			self._append_build_row(self._build_events[self._i_build])
			self._i_build += 1
		while self._i_action < len(self._action_events) and self._action_events[self._i_action].second <= cur:
			self._append_action_row(self._action_events[self._i_action])
			self._i_action += 1
		self._update_time_label()
		if cur >= self._total_seconds:
			self.timer.stop()
			self.btn_toggle.setText("播放") 
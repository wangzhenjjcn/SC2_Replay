import os
import traceback
from dataclasses import dataclass
from typing import List, Optional, Tuple, Dict

from PySide6.QtCore import Qt, QThread, Signal, QTimer, QEvent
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
	QSplitter,
	QWidget,
	QSlider,
	QComboBox,
)

try:
	import sc2reader  # type: ignore
except Exception:
	sc2reader = None  # type: ignore


# 基础中文映射（不全，未知则回退原文）
UNIT_ZH: Dict[str, str] = {
	"SCV": "SCV 采矿车",
	"Marine": "陆战队员",
	"Marauder": "掠夺者",
	"Reaper": "收割者",
	"Hellion": "地狱火战车",
	"SiegeTank": "攻城坦克",
	"Thor": "雷神",
	"Medivac": "医疗运输机",
	"Viking": "维京战机",
	"Banshee": "女妖战机",
	"Raven": "渡鸦",
	"Battlecruiser": "战列巡航舰",
	"Probe": "探机",
	"Zealot": "狂热者",
	"Stalker": "追猎者",
	"Sentry": "哨兵",
	"Adept": "使徒",
	"Immortal": "不朽者",
	"Colossus": "巨像",
	"Archon": "执政官",
	"Oracle": "神谕者",
	"Phoenix": "凤凰",
	"VoidRay": "虚空辉光舰",
	"Carrier": "航母",
	"Tempest": "风暴战舰",
	"Drone": "工蜂",
	"Zergling": "小狗",
	"Baneling": "爆虫",
	"Roach": "蟑螂",
	"Hydralisk": "刺蛇",
	"Lurker": "潜伏者",
	"Mutalisk": "异龙",
	"Corruptor": "腐化者",
	"BroodLord": "虫后母舰",
	"Viper": "蝰蛇",
	"Ultralisk": "雷兽",
	"Overlord": "主宰",
	"Queen": "虫后",
}
BUILDING_ZH: Dict[str, str] = {
	"CommandCenter": "指挥中心",
	"OrbitalCommand": "轨道指挥中心",
	"PlanetaryFortress": "行星要塞",
	"SupplyDepot": "补给站",
	"Barracks": "兵营",
	"Factory": "工厂",
	"Starport": "星港",
	"EngineeringBay": "工程站",
	"Armory": "军械库",
	"Bunker": "碉堡",
	"Nexus": "水晶枢纽",
	"Pylon": "水晶塔",
	"Gateway": "传送门",
	"CyberneticsCore": "机械控制核心",
	"RoboticsFacility": "机械研究所",
	"Stargate": "星门",
	"Forge": "锻炉",
	"TwilightCouncil": "暮光议会",
	"TemplarArchives": "圣堂档案馆",
	"FleetBeacon": "舰队信标",
	"Hatchery": "主巢",
	"Lair": "巢穴",
	"Hive": "虫巢",
	"SpawningPool": "母巢池",
	"RoachWarren": "蟑螂巢",
	"HydraliskDen": "刺蛇巢",
	"BanelingNest": "爆虫巢",
	"Spire": "尖塔",
	"UltraliskCavern": "雷兽洞",
	"EvolutionChamber": "进化腔",
}
UPGRADE_ZH: Dict[str, str] = {
	"Stimpack": "兴奋剂",
	"CombatShield": "作战护盾",
	"ConcussiveShells": "迟滞弹头",
	"Blink": "折跃",
	"Charge": "冲锋",
	"ExtendedThermalLance": "长热能枪",
	"CentrifugalHooks": "向心钩爪",
	"Burrow": "潜地",
	"GroovedSpines": "加长棘刺",
}
ABILITY_ZH: Dict[str, str] = {
	"Attack": "攻击",
	"Move": "移动",
	"Patrol": "巡逻",
	"Stop": "停止",
	"HoldPosition": "原地待命",
	"Build": "建造",
	"Train": "训练",
	"Stimpack": "兴奋剂",
}


def zh_unit(name: Optional[str], is_building: bool = False) -> str:
	if not name:
		return ""
	key = name.replace(" ", "")
	if is_building:
		return BUILDING_ZH.get(key, BUILDING_ZH.get(name, name))
	return UNIT_ZH.get(key, UNIT_ZH.get(name, name))


def zh_upgrade(name: Optional[str]) -> str:
	if not name:
		return ""
	key = name.replace(" ", "")
	return UPGRADE_ZH.get(key, UPGRADE_ZH.get(name, name))


def zh_ability(name: Optional[str]) -> str:
	if not name:
		return ""
	n = name.replace("_", " ")
	for k, v in ABILITY_ZH.items():
		if k.lower() in n.lower():
			return v
	return n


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
			unit_death_time: Dict[int, int] = {}
			unit_death_pos: Dict[int, Tuple[float, float]] = {}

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
					dx = getattr(e, 'x', None)
					dy = getattr(e, 'y', None)
					if unit is not None:
						unit_pos.pop(unit.id, None)
						owner = unit_owner.pop(unit.id, None)
						if owner and owner in player_units:
							player_units[owner].discard(unit.id)
						if dx is not None and dy is not None:
							unit_death_time[unit.id] = sec
							unit_death_pos[unit.id] = (float(dx), float(dy))
				elif ename == 'UnitPositionsEvent':
					# 批量位置更新
					for pu in getattr(e, 'positions', []) or []:
						try:
							uid = int(pu[0]); ux = float(pu[1]); uy = float(pu[2])
							unit_pos[uid] = (ux, uy, sec)
						except Exception:
							continue

			# 解析玩家事件，记录摄像机位置
			last_camera: Dict[str, Tuple[float, float, int]] = {}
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
				# 记录摄像机更新（名称在不同版本中可能不同，尽量兼容）
				if name in ('CameraEvent', 'CameraUpdateEvent') and pname:
					x = getattr(e, 'x', None); y = getattr(e, 'y', None)
					if x is not None and y is not None:
						last_camera[pname] = (float(x), float(y), sec)

				# Build related events
				if name in ('UnitBornEvent', 'UnitInitEvent', 'UnitDoneEvent'):
					unit_name = getattr(e, 'unit_type_name', None) or getattr(getattr(e, 'unit', None), 'name', None)
					unit_name = self._safe(unit_name) or '单位'
					etype = 'Unit'
					if name in ('UnitInitEvent', 'UnitDoneEvent'):
						etype = 'Building'
					if pname:
						cn = zh_unit(unit_name, is_building=(etype == 'Building'))
						build_events.append(BuildEvent(sec, pname, f"{cn}", etype))
				elif name == 'UpgradeCompleteEvent':
					upg = self._safe(getattr(e, 'upgrade_type_name', None)) or '升级'
					if pname:
						build_events.append(BuildEvent(sec, pname, f"{zh_upgrade(upg)}", 'Upgrade'))

				# Player actions (abilities)
				ability_name = getattr(e, 'ability_name', None)
				if ability_name and pname:
					action_events.append(ActionEvent(sec, pname, zh_ability(self._safe(ability_name) or '能力'), 'Ability'))
				# Selection/Camera etc
				if name in ('SelectionEvent', 'SetToHotkeyEvent', 'GetFromHotkeyEvent') and pname:
					action_events.append(ActionEvent(sec, pname, name, 'Control'))

				# 可疑检测：对敌方单位的目标型操作，但附近无己方单位、摄像机也未靠近，且单位最近位置有效
				if pname and name in ('TargetUnitCommandEvent', 'AbilityTargetUnitEvent', 'RightClickEvent'):
					target = getattr(e, 'target_unit', None) or getattr(e, 'target', None)
					try:
						uid = getattr(target, 'id', None) if target is not None else None
						owner = self._safe(getattr(getattr(target, 'owner', None), 'name', None)) if target is not None else None
					except Exception:
						uid = None
						owner = None
					# 过滤：只对可能为攻击/指向敌方的交互进行检测
					ab_name = self._safe(ability_name) or ''
					attack_like = ('attack' in ab_name.lower()) or (name == 'RightClickEvent')
					if uid is not None and owner and owner != pname and attack_like:
						pos = unit_pos.get(uid)
						# 位置若过旧（>3s），跳过判断，避免误报（无法确认当前是否可见）
						if pos is None:
							continue
						x, y, tpos = pos
						if abs(sec - tpos) > 3:
							continue
						# 查找己方单位在最近N秒内是否靠近
						N = 15
						R2 = 14 * 14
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
						# 摄像机靠近也视作知情
						if not seen:
							cam = last_camera.get(pname)
							if cam is not None:
								xc, yc, tc = cam
								if abs(tc - sec) <= 5:
									dx = xc - x; dy = yc - y
									if dx * dx + dy * dy <= (18 * 18):
										seen = True
						# 死亡可见：若该单位刚刚死亡且死亡点被己方单位或摄像机看到，则视作知情
						if not seen and uid in unit_death_time:
							dt = unit_death_time[uid]
							if abs(sec - dt) <= 4 and uid in unit_death_pos:
								dx, dy = unit_death_pos[uid]
								# 单位靠近死亡点（3秒内、半径14）
								for u_my in player_units.get(pname, set()):
									pinfo = unit_pos.get(u_my)
									if pinfo is None:
										continue
									x2, y2, t2 = pinfo
									if abs(t2 - dt) <= 3:
										dxx = x2 - dx; dyy = y2 - dy
										if dxx * dxx + dyy * dyy <= R2:
											seen = True
											break
								# 摄像机靠近死亡点（3秒内、半径18）
								if not seen:
									cam = last_camera.get(pname)
									if cam is not None:
										xc, yc, tc = cam
										if abs(tc - dt) <= 3:
											dxx = xc - dx; dyy = yc - dy
											if dxx * dxx + dyy * dyy <= (18 * 18):
												seen = True
						# 去重：同玩家短时间内的连续同类可疑操作只记录一次
						if not seen:
							desc = zh_ability(self._safe(getattr(e, 'ability_name', None)) or name)
							unit_name = self._safe(getattr(getattr(e, 'target_unit', None), 'name', None)) or '敌方单位'
							unit_name = zh_unit(unit_name)
							if suspicious_events and suspicious_events[-1].player == pname and (sec - suspicious_events[-1].second) <= 8:
								pass
							else:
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
	suspicious_detected = Signal(str, str, str)  # file_path, player, description

	def __init__(self, file_path: str, parent=None):
		super().__init__(parent)
		self.file_path = file_path
		self.setWindowTitle(f"回放查看 - {os.path.basename(file_path)}")
		self.resize(1200, 800)

		self.progress = QProgressBar()
		self.progress.setRange(0, 100)
		self.progress.setTextVisible(False)  # 隐藏文字，让进度条更像滑块
		self.label_time = QLabel("00:00 / 00:00")
		self.btn_toggle = QPushButton("暂停")
		self.speed_combo = QComboBox()
		self.speed_combo.addItems(["1x", "2x", "4x"])
		self.speed_combo.setCurrentText("1x")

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
		ctrl.addWidget(self.speed_combo)
		ctrl.addWidget(self.btn_toggle)
		layout.addLayout(ctrl)

		# main splitter: left (build + suspicious) | right (actions)
		splitter = QSplitter(Qt.Horizontal)

		left = QWidget()
		left_layout = QVBoxLayout(left)
		left_layout.addWidget(QLabel("建造顺序"))
		left_layout.addWidget(self.table_build, 1)
		left_layout.addWidget(QLabel("可疑操作（红色标记）"))
		left_layout.addWidget(self.table_susp, 1)

		right = QWidget()
		right_layout = QVBoxLayout(right)
		right_layout.addWidget(QLabel("玩家操作"))
		right_layout.addWidget(self.table_actions, 1)

		splitter.addWidget(left)
		splitter.addWidget(right)
		splitter.setStretchFactor(0, 1)
		splitter.setStretchFactor(1, 2)

		layout.addWidget(splitter, 1)

		self.btn_toggle.clicked.connect(self.toggle_play)
		self.progress.mousePressEvent = self._progress_mouse_press
		self.progress.mouseMoveEvent = self._progress_mouse_move
		self.progress.mouseReleaseEvent = self._progress_mouse_release
		self.speed_combo.currentTextChanged.connect(self._on_speed_changed)

		self._build_events: List[BuildEvent] = []
		self._action_events: List[ActionEvent] = []
		self._suspicious_events: List[SuspiciousEvent] = []
		self._player_colors: Dict[str, QColor] = {}
		self._total_seconds: int = 0
		self._cur_seconds: float = 0.0
		self._i_build = 0
		self._i_action = 0
		self._progress_dragging = False
		self._base_interval = 200

		# Auto-scroll behavior for actions/build/suspicious tables
		self._auto_scroll_actions: bool = True
		self._auto_scroll_build: bool = True
		self._auto_scroll_susp: bool = True
		sb_a = self.table_actions.verticalScrollBar()
		sb_b = self.table_build.verticalScrollBar()
		sb_s = self.table_susp.verticalScrollBar()
		sb_a.sliderPressed.connect(lambda: self._disable_auto_scroll('a'))
		sb_b.sliderPressed.connect(lambda: self._disable_auto_scroll('b'))
		sb_s.sliderPressed.connect(lambda: self._disable_auto_scroll('s'))
		sb_a.sliderReleased.connect(lambda: self._maybe_enable_auto_scroll('a'))
		sb_b.sliderReleased.connect(lambda: self._maybe_enable_auto_scroll('b'))
		sb_s.sliderReleased.connect(lambda: self._maybe_enable_auto_scroll('s'))
		self.table_actions.viewport().installEventFilter(self)
		self.table_build.viewport().installEventFilter(self)
		self.table_susp.viewport().installEventFilter(self)

		self.timer = QTimer(self)
		self.timer.setInterval(self._base_interval)
		self.timer.timeout.connect(self._tick)

		self.worker = ReplayEventWorker(self.file_path)
		self.worker.finished_ok.connect(self._on_parsed)
		self.worker.error.connect(self._on_error)
		self.worker.start()

	def _progress_mouse_press(self, event):
		if event.button() == Qt.LeftButton:
			self._progress_dragging = True
			self._update_progress_from_mouse(event)

	def _progress_mouse_move(self, event):
		if self._progress_dragging and self._total_seconds > 0:
			self._update_progress_from_mouse(event)

	def _progress_mouse_release(self, event):
		self._progress_dragging = False

	def _update_progress_from_mouse(self, event):
		if self._total_seconds <= 0:
			return
		# 计算鼠标在进度条上的相对位置
		rect = self.progress.rect()
		x = event.x()
		if x < 0:
			x = 0
		elif x > rect.width():
			x = rect.width()
		
		# 计算目标时间
		ratio = x / rect.width()
		target_seconds = ratio * self._total_seconds
		self._cur_seconds = target_seconds
		
		# 重新定位事件索引
		self._i_build = 0
		self._i_action = 0
		for i, ev in enumerate(self._build_events):
			if ev.second > target_seconds:
				break
			self._i_build = i + 1
		for i, ev in enumerate(self._action_events):
			if ev.second > target_seconds:
				break
			self._i_action = i + 1
		
		# 清空表格并重新填充到当前位置
		self._refresh_tables_to_current()
		# 更新进度条显示
		self.progress.setValue(int(ratio * 100))



	def _on_speed_changed(self, speed_text: str):
		speed = float(speed_text.replace('x', ''))
		self.timer.setInterval(int(self._base_interval / speed))

	def _refresh_tables_to_current(self):
		# 清空表格
		self.table_build.setRowCount(0)
		self.table_actions.setRowCount(0)
		# 重新填充到当前位置
		for ev in self._build_events[:self._i_build]:
			self._append_build_row(ev)
		for ev in self._action_events[:self._i_action]:
			self._append_action_row(ev)
		self._update_time_label()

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
			# 发送可疑事件信号给主窗口
			self.suspicious_detected.emit(self.file_path, ev.player, ev.description)
		if self._auto_scroll_susp:
			self.table_susp.scrollToBottom()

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
		if not self._progress_dragging:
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
		if self._auto_scroll_build:
			self.table_build.scrollToBottom()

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
		appended_actions = False
		while self._i_action < len(self._action_events) and self._action_events[self._i_action].second <= cur:
			self._append_action_row(self._action_events[self._i_action])
			self._i_action += 1
			appended_actions = True
		if appended_actions and self._auto_scroll_actions:
			self.table_actions.scrollToBottom()
		self._update_time_label()
		if cur >= self._total_seconds:
			self.timer.stop()
			self.btn_toggle.setText("播放")

	def _disable_auto_scroll(self, which: str):
		if which == 'a':
			self._auto_scroll_actions = False
		elif which == 'b':
			self._auto_scroll_build = False
		elif which == 's':
			self._auto_scroll_susp = False

	def _maybe_enable_auto_scroll(self, which: str):
		if which == 'a':
			sb = self.table_actions.verticalScrollBar()
			if sb.value() >= sb.maximum():
				self._auto_scroll_actions = True
		elif which == 'b':
			sb = self.table_build.verticalScrollBar()
			if sb.value() >= sb.maximum():
				self._auto_scroll_build = True
		elif which == 's':
			sb = self.table_susp.verticalScrollBar()
			if sb.value() >= sb.maximum():
				self._auto_scroll_susp = True

	def eventFilter(self, obj, event):
		if obj is self.table_actions.viewport():
			if event.type() in (QEvent.Wheel, QEvent.MouseButtonPress, QEvent.MouseMove):
				self._auto_scroll_actions = False
				return False
		if obj is self.table_build.viewport():
			if event.type() in (QEvent.Wheel, QEvent.MouseButtonPress, QEvent.MouseMove):
				self._auto_scroll_build = False
				return False
		if obj is self.table_susp.viewport():
			if event.type() in (QEvent.Wheel, QEvent.MouseButtonPress, QEvent.MouseMove):
				self._auto_scroll_susp = False
				return False
		return super().eventFilter(obj, event) 
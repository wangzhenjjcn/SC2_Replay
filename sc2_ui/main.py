import os
import sys
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional, Dict, Tuple
from collections import defaultdict
import concurrent.futures

from PySide6.QtCore import Qt, QThread, Signal, QAbstractTableModel, QModelIndex, QTimer
from PySide6.QtWidgets import (
	QApplication,
	QMainWindow,
	QWidget,
	QVBoxLayout,
	QHBoxLayout,
	QPushButton,
	QFileDialog,
	QTableView,
	QHeaderView,
	QLabel,
	QLineEdit,
	QStatusBar,
	QMessageBox,
	QSpinBox,
	QCheckBox,
)
from PySide6.QtGui import QColor

from .viewer import ReplayViewerDialog

# Optional imports guarded
try:
	import sc2reader  # type: ignore
except Exception:
	sc2reader = None  # type: ignore

try:
	from mpyq import MPQArchive  # type: ignore
	from s2protocol import versions as s2versions  # type: ignore
except Exception:
	MPQArchive = None  # type: ignore
	s2versions = None  # type: ignore

import pandas as pd


@dataclass
class ReplayRecord:
	file_path: str
	match_time: Optional[datetime]
	match_type: Optional[str]
	map_name: Optional[str]
	player_a: Optional[str]
	player_b: Optional[str]
	result: Optional[str]
	duration: Optional[timedelta]
	suspicious: bool = False
	suspicious_player: Optional[str] = None
	suspicious_reason: Optional[str] = None

	def _fmt_dt(self, d: Optional[datetime]) -> str:
		return d.strftime("%Y-%m-%d %H:%M:%S") if d else ""

	def _fmt_td(self, t: Optional[timedelta]) -> str:
		if not t:
			return ""
		total_seconds = int(t.total_seconds())
		return f"{total_seconds // 60:02d}:{total_seconds % 60:02d}"

	def to_display_row(self) -> List[str]:
		return [
			self._fmt_dt(self.match_time),
			self.match_type or "",
			self.map_name or "",
			self.player_a or "",
			self.player_b or "",
			self.result or "",
			self._fmt_td(self.duration),
			os.path.basename(self.file_path),
			"是" if self.suspicious else "否",
			self.suspicious_player or "",
			self.suspicious_reason or "",
		]


class ReplayTableModel(QAbstractTableModel):
	HEADERS = [
		"对战时间",
		"对战类型",
		"地图名称",
		"玩家A",
		"玩家B",
		"胜利/战败",
		"游戏时长",
		"文件名",
		"是否可疑",
		"可疑玩家",
		"可疑原因",
	]

	def __init__(self, records: List[ReplayRecord]):
		super().__init__()
		self._records = records

	def rowCount(self, parent=QModelIndex()) -> int:  # type: ignore[override]
		return len(self._records)

	def columnCount(self, parent=QModelIndex()) -> int:  # type: ignore[override]
		return len(self.HEADERS)

	def data(self, index, role=Qt.DisplayRole):
		if not index.isValid():
			return None
		
		record = self._records[index.row()]
		if not record:
			return None
		
		if role == Qt.DisplayRole:
			col = index.column()
			if col < len(record.to_display_row()):
				return record.to_display_row()[col]
			return ""
		elif role == Qt.BackgroundRole:
			# 可疑录像用黄色背景，其他用默认
			if record.suspicious:
				return QColor('#ffffcc')  # 浅黄色
			return None
		elif role == Qt.ForegroundRole:
			# 可疑录像用黑色文字，确保在黄色背景上可读
			if record.suspicious:
				return QColor('#000000')  # 黑色
			return None
		elif role == Qt.UserRole:
			return record
		
		return None

	def headerData(self, section: int, orientation: Qt.Orientation, role=Qt.DisplayRole):  # type: ignore[override]
		if role != Qt.DisplayRole:
			return None
		if orientation == Qt.Horizontal:
			return self.HEADERS[section]
		return str(section + 1)

	def setRecords(self, records: List[ReplayRecord]):
		self.beginResetModel()
		self._records = records
		self.endResetModel()

	def appendRecord(self, record: ReplayRecord):
		# 插入到开头，让可疑的置顶
		if record.suspicious:
			self.beginInsertRows(QModelIndex(), 0, 0)
			self._records.insert(0, record)
			self.endInsertRows()
		else:
			row = len(self._records)
			self.beginInsertRows(QModelIndex(), row, row)
			self._records.append(record)
			self.endInsertRows()

	def sortRecords(self):
		"""重新排序记录，可疑的置顶"""
		self.beginResetModel()
		self._records.sort(key=lambda r: (not r.suspicious, r.match_time or datetime.min))
		self.endResetModel()

	def recordAt(self, row: int) -> Optional[ReplayRecord]:
		if 0 <= row < len(self._records):
			return self._records[row]
		return None

	def records(self) -> List[ReplayRecord]:
		return self._records

	def sort(self, column: int, order: Qt.SortOrder = Qt.AscendingOrder):  # type: ignore[override]
		reverse = (order == Qt.DescendingOrder)
		def sort_key(r: ReplayRecord):
			if column == 0:
				return r.match_time or datetime.min
			elif column == 1:
				return (r.match_type or "").lower()
			elif column == 2:
				return (r.map_name or "").lower()
			elif column == 3:
				return (r.player_a or "").lower()
			elif column == 4:
				return (r.player_b or "").lower()
			elif column == 5:
				return (r.result or "").lower()
			elif column == 6:
				return r.duration or timedelta(0)
			elif column == 7:
				return os.path.basename(r.file_path).lower()
			elif column == 8:
				return 1 if r.suspicious else 0
			elif column == 9:
				return (r.suspicious_player or "").lower()
			elif column == 10:
				return (r.suspicious_reason or "").lower()
			return 0
		self.layoutAboutToBeChanged.emit()
		self._records.sort(key=sort_key, reverse=reverse)
		self.layoutChanged.emit()


def _safe_decode(name: object) -> Optional[str]:
	if name is None:
		return None
	if isinstance(name, bytes):
		try:
			return name.decode('utf-8', errors='ignore')
		except Exception:
			return str(name)
	return str(name)


def _derive_match_type(category: Optional[str], team_sizes: List[int]) -> Optional[str]:
	cat = (category or '').lower()
	is_custom = any(k in cat for k in (
		'custom', 'private', 'arcade', 'user', '好友', '自定义', '自定'
	)) if category else None

	# 规范化队伍规模
	sizes = [s for s in team_sizes if isinstance(s, int) and s > 0]
	if sizes:
		# 混战：多个队伍且均为1人
		if all(s == 1 for s in sizes) and len(sizes) > 2:
			return '混战'
		# 标准对战：两队且人数相等（1..4）
		if len(sizes) == 2 and sizes[0] == sizes[1] and sizes[0] in (1, 2, 3, 4):
			base = f"{sizes[0]}v{sizes[1]}"
			if is_custom is True:
				return base + '自定义'
			elif is_custom is False:
				return base
			else:
				# 未知是否自定义，默认返回标准模式
				return base
		# 其他：若为自定义，且总人数>2，标注多人自定义
		total = sum(sizes)
		if is_custom is True:
			if total > 2:
				return '多人自定义'
			return '其他自定义'
		# 未知/非自定义：根据规模给出尽量合理的分类
		if total > 2:
			return '多人自定义'
		return '其他自定义'
	# 没有队伍规模信息
	if is_custom is True:
		return '其他自定义'
	return None


def _light_suspicion_scan_sc2reader(replay, path: Optional[str] = None) -> Tuple[bool, Optional[str], Optional[str]]:
	"""更严格的快速可疑检测，在扫描阶段使用：
	- 仅在目标单位最近位置为新鲜数据（<=2s）时才判定
	- 己方阵营（含队友）单位在近距离（半径14，时间窗15s）或摄像机近距（半径18，5s内）视作已知情
	- 单位死亡后4s内，若死亡点在阵营单位3s/半径14或摄像机3s/半径18附近，视作已知情
	- 仅对攻击/右键等目标型交互进行检测
	若路径包含“err”，命中时会在同目录生成/追加 analysis.csv 以便调参。
	返回: (是否可疑, 玩家名, 原因)
	"""
	try:
		from typing import Dict, Tuple as _Tuple
		import csv, os
		unit_pos: Dict[int, _Tuple[float, float, int]] = {}
		unit_owner: Dict[int, str] = {}
		player_units: Dict[str, set] = {}
		unit_death_time: Dict[int, int] = {}
		unit_death_pos: Dict[int, _Tuple[float, float]] = {}
		player_team: Dict[str, int] = {}

		# 初始化玩家集合与队伍映射
		players = getattr(replay, 'players', []) or []
		for p in players:
			name = getattr(p, 'name', None)
			if name:
				player_units[str(name)] = set()
				try:
					player_team[str(name)] = int(getattr(p, 'team', None) or 0)
				except Exception:
					player_team[str(name)] = 0

		# 跟踪事件：单位位置/归属、死亡时间位置
		for e in getattr(replay, 'tracker_events', []) or []:
			ename = getattr(e, 'name', '')
			sec = int(getattr(e, 'second', 0))
			if ename in ('UnitBornEvent', 'UnitInitEvent'):
				unit = getattr(e, 'unit', None)
				ux = getattr(e, 'x', None); uy = getattr(e, 'y', None)
				if unit is not None and ux is not None and uy is not None:
					unit_pos[unit.id] = (float(ux), float(uy), sec)
					owner_name = _safe_decode(getattr(getattr(unit, 'owner', None), 'name', None))
					if owner_name:
						unit_owner[unit.id] = owner_name
						player_units.setdefault(owner_name, set()).add(unit.id)
			elif ename == 'UnitDiedEvent':
				unit = getattr(e, 'unit', None)
				dx = getattr(e, 'x', None); dy = getattr(e, 'y', None)
				if unit is not None:
					unit_pos.pop(unit.id, None)
					owner = unit_owner.pop(unit.id, None)
					if owner and owner in player_units:
						player_units[owner].discard(unit.id)
					if dx is not None and dy is not None:
						unit_death_time[unit.id] = sec
						unit_death_pos[unit.id] = (float(dx), float(dy))
			elif ename == 'UnitPositionsEvent':
				for pu in getattr(e, 'positions', []) or []:
					try:
						uid = int(pu[0]); ux = float(pu[1]); uy = float(pu[2])
						unit_pos[uid] = (ux, uy, sec)
					except Exception:
						continue

		# 记录最近摄像机位置
		last_camera: Dict[str, _Tuple[float, float, int]] = {}
		for e in getattr(replay, 'events', []) or []:
			sec = getattr(e, 'second', None)
			if sec is None:
				continue
			sec = int(sec)
			p = getattr(e, 'player', None)
			pname = str(getattr(p, 'name', '')) if p and getattr(p, 'name', None) else None
			name = getattr(e, 'name', '')
			if name in ('CameraEvent', 'CameraUpdateEvent') and pname:
				x = getattr(e, 'x', None); y = getattr(e, 'y', None)
				if x is not None and y is not None:
					last_camera[pname] = (float(x), float(y), sec)

		def _write_debug(row: list):
			if not path:
				return
			pl = path.lower()
			if os.sep + 'err' + os.sep not in pl and not pl.endswith(os.sep + 'err') and 'err' + os.sep not in pl:
				return
			try:
				rep = os.path.join(os.path.dirname(path), 'analysis.csv')
				first = not os.path.exists(rep)
				with open(rep, 'a', newline='', encoding='utf-8') as f:
					w = csv.writer(f)
					if first:
						w.writerow(['file', 'second', 'player', 'event', 'ability', 'fresh', 'seen_units', 'seen_camera', 'seen_death'])
					w.writerow(row)
			except Exception:
				pass

		# 再次遍历玩家操作，进行可疑检测（考虑队友视野）
		for e in getattr(replay, 'events', []) or []:
			sec = getattr(e, 'second', None)
			if sec is None:
				continue
			sec = int(sec)
			p = getattr(e, 'player', None)
			pname = str(getattr(p, 'name', '')) if p and getattr(p, 'name', None) else None
			if not pname:
				continue
			ename = getattr(e, 'name', '')
			ability_name = _safe_decode(getattr(e, 'ability_name', None))
			if ename in ('TargetUnitCommandEvent', 'AbilityTargetUnitEvent', 'RightClickEvent'):
				target = getattr(e, 'target_unit', None) or getattr(e, 'target', None)
				uid = getattr(target, 'id', None) if target is not None else None
				owner = _safe_decode(getattr(getattr(target, 'owner', None), 'name', None)) if target is not None else None
				attack_like = False
				if ability_name:
					attack_like = ('attack' in ability_name.lower())
				if ename == 'RightClickEvent':
					attack_like = True
				if uid is not None and owner and owner != pname and attack_like:
					pos = unit_pos.get(uid)
					if pos is None:
						continue
					x, y, tpos = pos
					fresh = abs(sec - tpos) <= 2
					if not fresh:
						continue
					# 敌方单位是否被己方阵营单位看见
					N = 15
					R2 = 14 * 14
					seen_units = False
					my_team = player_team.get(pname, -1)
					for ally, units in player_units.items():
						if player_team.get(ally, -2) != my_team:
							continue
						for u_my in units:
							pinfo = unit_pos.get(u_my)
							if pinfo is None:
								continue
							x2, y2, t2 = pinfo
							if abs(t2 - sec) <= N:
								dx = x2 - x; dy = y2 - y
								if dx * dx + dy * dy <= R2:
									seen_units = True
									break
						if seen_units:
							break
					# 摄像机可见
					seen_camera = False
					if not seen_units:
						cam = last_camera.get(pname)
						if cam is not None:
							xc, yc, tc = cam
							if abs(tc - sec) <= 5:
								dx = xc - x; dy = yc - y
								if dx * dx + dy * dy <= (18 * 18):
									seen_camera = True
					# 死亡点可见
					seen_death = False
					if not (seen_units or seen_camera) and uid in unit_death_time:
						dt = unit_death_time[uid]
						if abs(sec - dt) <= 4 and uid in unit_death_pos:
							dx, dy = unit_death_pos[uid]
							for ally, units in player_units.items():
								if player_team.get(ally, -2) != my_team:
									continue
								for u_my in units:
									pinfo = unit_pos.get(u_my)
									if pinfo is None:
										continue
									x2, y2, t2 = pinfo
									if abs(t2 - dt) <= 3:
										dxx = x2 - dx; dyy = y2 - dy
										if dxx * dxx + dyy * dyy <= R2:
											seen_death = True
											break
							if seen_death:
								pass
							else:
								cam = last_camera.get(pname)
								if cam is not None:
									xc, yc, tc = cam
									if abs(tc - dt) <= 3:
										dxx = xc - dx; dyy = yc - dy
										if dxx * dxx + dyy * dyy <= (18 * 18):
											seen_death = True
					# 若仍未见到，则判可疑并记录
					if not (seen_units or seen_camera or seen_death):
						reason = '对不可见单位进行攻击/右键指令'
						_write_debug([
							path or '', sec, pname, ename, ability_name or '',
							'Y' if fresh else 'N',
							'Y' if seen_units else 'N',
							'Y' if seen_camera else 'N',
							'Y' if seen_death else 'N'
						])
						return True, pname, reason
		return False, None, None
	except Exception:
		return False, None, None


def parse_replay(path: str) -> ReplayRecord:
	# Prefer sc2reader
	if sc2reader is not None:
		try:
			replay = sc2reader.load_replay(path, load_level=3)
			match_time = getattr(replay, "start_time", None)
			if not isinstance(match_time, datetime):
				match_time = None

			map_name = _safe_decode(getattr(replay, "map_name", None))

			# match type
			try:
				category = _safe_decode(getattr(replay, "category", None))
			except Exception:
				category = None
			team_sizes: List[int] = []
			if getattr(replay, 'teams', None):
				for t in replay.teams:
					team_sizes.append(len(getattr(t, 'players', []) or []))
			match_type = _derive_match_type(category, team_sizes)

			# players
			players = [p for p in getattr(replay, "players", []) if getattr(p, "name", None)]
			player_names = [str(p.name) for p in players]
			player_a = player_names[0] if len(player_names) > 0 else None
			player_b = player_names[1] if len(player_names) > 1 else ",".join(player_names[1:]) if len(player_names) > 2 else None

			# result
			winner_names: List[str] = []
			win_team = getattr(replay, "winner", None)
			if win_team is not None:
				winner_names = [str(p.name) for p in getattr(win_team, 'players', []) if getattr(p, 'name', None)]
			elif getattr(replay, 'players', None):
				winner_names = [str(p.name) for p in replay.players if getattr(p, 'result', None) == 'Win']
			result = None
			if player_a:
				if player_a in winner_names:
					result = "胜利"
				elif winner_names:
					result = "战败"

			# duration
			duration = getattr(replay, "game_length", None)
			if not isinstance(duration, timedelta):
				duration = None

			# suspicion quick check
			suspicious, suspicious_player, suspicious_reason = _light_suspicion_scan_sc2reader(replay, path)
			if suspicious:
				suspicious_details = {
					"player": suspicious_player,
					"reason": suspicious_reason,
				}
			else:
				suspicious_details = {}

			return ReplayRecord(
				file_path=path,
				match_time=match_time,
				match_type=match_type,
				map_name=map_name,
				player_a=player_a,
				player_b=player_b,
				result=result,
				duration=duration,
				suspicious=suspicious,
				suspicious_player=suspicious_details.get("player"),
				suspicious_reason=suspicious_details.get("reason"),
			)
		except Exception:
			pass

	# Fallback s2protocol
	if MPQArchive is None or s2versions is None:
		raise RuntimeError("未安装 sc2reader，且 s2protocol/mpyq 不可用。请安装依赖后重试。")

	archive = MPQArchive(path)
	header = archive.header['user_data_header']
	base_build = header['ngdp']['build']
	try:
		protocol = s2versions.build(base_build)
	except Exception:
		best = max([b for b in s2versions.VERSIONS if b <= base_build])
		protocol = s2versions.build(best)

	details = protocol.decode_replay_details(archive.read_file('replay.details'))
	init_data = protocol.decode_replay_initdata(archive.read_file('replay.initData'))
	game_events = protocol.decode_replay_game_events(archive.read_file('replay.game.events'))
	tracker_events = protocol.decode_replay_tracker_events(archive.read_file('replay.tracker.events')) if hasattr(protocol, 'decode_replay_tracker_events') else []

	# time
	match_time = None
	try:
		attr = details.get('m_timeUTC') or details.get('m_timeLocalOffset')
		if attr and isinstance(attr, int):
			match_time = datetime.utcfromtimestamp(attr / 10000000 - 11644473600)
	except Exception:
		match_time = None

	# map
	map_name = None
	try:
		map_name = init_data.get('m_syncLobbyState', {}).get('m_gameDescription', {}).get('m_mapFileName')
		map_name = _safe_decode(map_name)
	except Exception:
		map_name = None

	# players
	players = details.get('m_playerList', []) or []
	player_names = [_safe_decode(p.get('m_name')) for p in players]
	player_names = [p for p in player_names if p]
	player_a = player_names[0] if len(player_names) > 0 else None
	player_b = player_names[1] if len(player_names) > 1 else ",".join(player_names[1:]) if len(player_names) > 2 else None

	# derive team sizes if possible
	team_sizes: List[int] = []
	try:
		teams = init_data.get('m_syncLobbyState', {}).get('m_lobbyState', {}).get('m_slots', []) or []
		# group by team id
		from collections import defaultdict
		team_to_count = defaultdict(int)
		for s in teams:
			team_id = s.get('m_teamId', 0)
			if s.get('m_workingSetSlotId', -1) >= 0:  # occupied
				team_to_count[team_id] += 1
		team_sizes = list(team_to_count.values())
	except Exception:
		team_sizes = []

	# category-like
	category = None
	try:
		map_cat = init_data.get('m_syncLobbyState', {}).get('m_gameDescription', {}).get('m_gameOptions', {}).get('m_amm', None)
		if map_cat:
			category = 'custom'
	except Exception:
		category = None

	match_type = _derive_match_type(category, team_sizes)

	# results
	winner_names: List[str] = []
	for p in players:
		if p.get('m_result') == 1:
			name = _safe_decode(p.get('m_name'))
			if name:
				winner_names.append(name)
	result = None
	if player_a:
		if player_a in winner_names:
			result = "胜利"
		elif winner_names:
			result = "战败"

	# duration
	last_ts = 0
	for ev in game_events:
		last_ts = max(last_ts, ev.get('_gameloop', 0))
	duration = timedelta(seconds=int(last_ts / 16)) if last_ts else None

	# Fallback 简化：未实现完整可疑检测
	suspicious = False
	suspicious_details = {}

	return ReplayRecord(
		file_path=path,
		match_time=match_time,
		match_type=match_type,
		map_name=map_name,
		player_a=player_a,
		player_b=player_b,
		result=result,
		duration=duration,
		suspicious=suspicious,
		suspicious_player=suspicious_details.get("player"),
		suspicious_reason=suspicious_details.get("reason"),
	)


def process_parse_task(path: str) -> Optional[ReplayRecord]:
	# Top-level wrapper for ProcessPoolExecutor pickling
	try:
		return parse_replay(path)
	except Exception:
		return None


def _get_default_sc2_dir() -> str:
	base = os.path.expanduser("~")
	doc = os.path.join(base, "Documents")
	return os.path.join(doc, "StarCraft II")


class MainWindow(QMainWindow):
	def __init__(self):
		super().__init__()
		self.setWindowTitle("SC2 录像解析器 (Qt6)")
		self.resize(1200, 700)

		self.records: List[ReplayRecord] = []
		self.worker: Optional[ScanWorker] = None
		self._pending: List[ReplayRecord] = []
		self._flush_timer = QTimer(self)
		self._flush_timer.setInterval(50)
		self._flush_timer.timeout.connect(self._flush_pending)

		root_widget = QWidget()
		root_layout = QVBoxLayout(root_widget)

		toolbar = QHBoxLayout()
		self.dir_edit = QLineEdit()
		self.dir_edit.setPlaceholderText("选择要扫描的目录…")
		self.dir_edit.setText(_get_default_sc2_dir())
		btn_browse = QPushButton("浏览…")
		btn_scan = QPushButton("扫描")
		btn_export = QPushButton("导出Excel")
		self.spin_threads = QSpinBox()
		self.spin_threads.setRange(1, 64)
		default_threads = max(2, min(61, (os.cpu_count() or 4) * 2))
		self.spin_threads.setValue(default_threads)
		self.chk_process = QCheckBox("多进程")
		self.chk_process.setChecked(True)

		toolbar.addWidget(QLabel("目录:"))
		toolbar.addWidget(self.dir_edit, 1)
		toolbar.addWidget(btn_browse)
		toolbar.addWidget(QLabel("线程数:"))
		toolbar.addWidget(self.spin_threads)
		toolbar.addWidget(self.chk_process)
		toolbar.addWidget(btn_scan)
		toolbar.addWidget(btn_export)

		self.table = QTableView()
		self.model = ReplayTableModel(self.records)
		self.table.setModel(self.model)
		self.table.setSelectionBehavior(QTableView.SelectRows)
		self.table.setAlternatingRowColors(True)
		self.table.doubleClicked.connect(self.on_double_click)
		# 启用右键菜单
		self.table.setContextMenuPolicy(Qt.CustomContextMenu)
		self.table.customContextMenuRequested.connect(self._show_context_menu)
		self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
		self.table.setSortingEnabled(True) # Enable sorting

		root_layout.addLayout(toolbar)
		root_layout.addWidget(self.table, 1)

		self.setCentralWidget(root_widget)
		self.setStatusBar(QStatusBar())

		btn_browse.clicked.connect(self.on_browse)
		btn_scan.clicked.connect(self.on_scan)
		btn_export.clicked.connect(self.on_export)

	def on_browse(self):
		directory = QFileDialog.getExistingDirectory(self, "选择目录", self.dir_edit.text() or os.path.expanduser("~"))
		if directory:
			self.dir_edit.setText(directory)

	def on_scan(self):
		if self.worker and self.worker.isRunning():
			QMessageBox.information(self, "提示", "正在扫描中，请稍候…")
			return
		dir_path = self.dir_edit.text().strip()
		if not dir_path or not os.path.isdir(dir_path):
			QMessageBox.warning(self, "错误", "请选择有效的目录")
			return

		self.statusBar().showMessage("开始扫描…")
		self.records = []
		self._pending = []
		self.model.setRecords(self.records)

		max_workers = int(self.spin_threads.value())
		use_processes = bool(self.chk_process.isChecked())
		self.worker = ScanWorker(dir_path, max_workers=max_workers, use_processes=use_processes)
		self.worker.progress.connect(lambda p: self.statusBar().showMessage(f"进度: {p}%"))
		self.worker.message.connect(lambda m: self.statusBar().showMessage(m))
		self.worker.item_parsed.connect(self.on_item_parsed)
		self.worker.finished_with.connect(self.on_scan_finished)
		self.worker.start()

	def on_item_parsed(self, record: ReplayRecord):
		self._pending.append(record)
		if not self._flush_timer.isActive():
			self._flush_timer.start()

	def _flush_pending(self):
		if not self._pending:
			self._flush_timer.stop()
			return
		self.table.setUpdatesEnabled(False)
		# 每次刷新最多插入一定数量，避免一次操作过大
		batch = 200
		for _ in range(min(batch, len(self._pending))):
			rec = self._pending.pop(0)
			self.records.append(rec)
			self.model.appendRecord(rec)
		self.table.setUpdatesEnabled(True)
		self.table.viewport().update()
		if not self._pending:
			self._flush_timer.stop()

	def on_scan_finished(self, total: int):
		self._flush_pending()
		self.statusBar().showMessage(f"完成。共 {total} 个录像")

	def on_double_click(self, index):
		if not index.isValid():
			return
		record = self.model.recordAt(index.row())
		if not record:
			return
		
		# 打开回放查看器
		self._open_replay_viewer(record.file_path)

	def _on_suspicious_detected(self, file_path: str, player: str, description: str):
		# 在主列表中找到对应的录像并标记为可疑
		for i, record in enumerate(self.records):
			if record.file_path == file_path:
				record.suspicious = True
				# 通知模型数据已更改
				index = self.model.index(i, 0)
				self.model.dataChanged.emit(index, index)
				# 重新排序，让可疑的置顶
				self.model.sortRecords()
				break

	def _show_context_menu(self, position):
		# 获取右键点击的行
		index = self.table.indexAt(position)
		if not index.isValid():
			return
		
		record = self.model.recordAt(index.row())
		if not record:
			return
		
		# 创建右键菜单
		from PySide6.QtWidgets import QMenu
		menu = QMenu(self)
		
		# 添加菜单项
		open_location_action = menu.addAction("打开文件所在位置")
		open_replay_action = menu.addAction("打开回放查看器")
		
		# 显示菜单并获取用户选择
		action = menu.exec(self.table.mapToGlobal(position))
		
		if action == open_location_action:
			self._open_file_location(record.file_path)
		elif action == open_replay_action:
			self._open_replay_viewer(record.file_path)

	def _open_file_location(self, file_path: str):
		"""打开文件所在位置"""
		import os
		import subprocess
		import platform
		
		try:
			file_dir = os.path.dirname(file_path)
			if platform.system() == "Windows":
				subprocess.run(["explorer", "/select,", file_path], check=True)
			elif platform.system() == "Darwin":  # macOS
				subprocess.run(["open", "-R", file_path], check=True)
			else:  # Linux
				subprocess.run(["xdg-open", file_dir], check=True)
		except Exception as e:
			from PySide6.QtWidgets import QMessageBox
			QMessageBox.warning(self, "错误", f"无法打开文件位置：{str(e)}")

	def _open_replay_viewer(self, file_path: str):
		"""打开回放查看器"""
		from .viewer import ReplayViewerDialog
		dialog = ReplayViewerDialog(file_path, self)
		# 连接可疑事件信号
		dialog.suspicious_detected.connect(self._on_suspicious_detected)
		dialog.exec()

	def on_export(self):
		if not self.records:
			QMessageBox.information(self, "提示", "无数据可导出")
			return
		path, _ = QFileDialog.getSaveFileName(self, "导出为Excel", os.path.join(os.path.expanduser("~"), "sc2_replays.xlsx"), "Excel 文件 (*.xlsx)")
		if not path:
			return
		try:
			rows = []
			for r in self.records:
				row = r.to_display_row()
				rows.append({
					"对战时间": row[0],
					"对战类型": row[1],
					"地图名称": row[2],
					"玩家A": row[3],
					"玩家B": row[4],
					"胜利/战败": row[5],
					"游戏时长": row[6],
					"文件名": row[7],
					"是否可疑": row[8],
					"可疑玩家": row[9],
					"可疑原因": row[10],
				})
			df = pd.DataFrame(rows)
			df.to_excel(path, index=False)
			self.statusBar().showMessage(f"已导出: {path}")
		except Exception as e:
			traceback.print_exc()
			QMessageBox.critical(self, "导出失败", str(e))

# Worker placed after MainWindow to preserve readability
class ScanWorker(QThread):
	progress = Signal(int)
	message = Signal(str)
	item_parsed = Signal(object)
	finished_with = Signal(int)

	def __init__(self, root_dir: str, max_workers: Optional[int] = None, use_processes: bool = True):
		super().__init__()
		self.root_dir = root_dir
		self.max_workers = max_workers or max(2, (os.cpu_count() or 4))
		self.use_processes = use_processes

	def run(self):  # type: ignore[override]
		paths: List[str] = []
		for dirpath, _dirnames, filenames in os.walk(self.root_dir):
			for name in filenames:
				if name.lower().endswith(".sc2replay"):
					paths.append(os.path.join(dirpath, name))

		total = len(paths)
		if total == 0:
			self.progress.emit(100)
			self.finished_with.emit(0)
			return

		count_done = 0
		self.message.emit(f"开始解析 {total} 个录像…")

		def _task(p: str) -> Optional[ReplayRecord]:
			# Not used anymore (kept for backward compatibility)
			return None

		executor_cls = concurrent.futures.ProcessPoolExecutor if self.use_processes else concurrent.futures.ThreadPoolExecutor
		workers = max(1, min(self.max_workers, len(paths)))
		if self.use_processes:
			workers = min(workers, 61)
		with executor_cls(max_workers=workers) as executor:
			if self.use_processes:
				futures = [executor.submit(process_parse_task, p) for p in paths]
			else:
				futures = [executor.submit(parse_replay, p) for p in paths]
			for future in concurrent.futures.as_completed(futures):
				rec = future.result()
				count_done += 1
				self.progress.emit(int(count_done * 100 / total))
				if rec is not None:
					self.item_parsed.emit(rec)

		self.finished_with.emit(total)


def run():
	app = QApplication(sys.argv)
	win = MainWindow()
	win.show()
	sys.exit(app.exec()) 
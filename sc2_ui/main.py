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
	]

	def __init__(self, records: List[ReplayRecord]):
		super().__init__()
		self._records = records

	def rowCount(self, parent=QModelIndex()) -> int:  # type: ignore[override]
		return len(self._records)

	def columnCount(self, parent=QModelIndex()) -> int:  # type: ignore[override]
		return len(self.HEADERS)

	def data(self, index: QModelIndex, role=Qt.DisplayRole):  # type: ignore[override]
		if not index.isValid():
			return None
		record = self._records[index.row()]
		if role == Qt.DisplayRole:
			row = record.to_display_row()
			return row[index.column()]
		if role == Qt.BackgroundRole and record.suspicious:
			return QColor('#ffcccc')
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
		row = len(self._records)
		self.beginInsertRows(QModelIndex(), row, row)
		self._records.append(record)
		self.endInsertRows()
		# 将可疑项置顶：简单做法是重排
		if record.suspicious:
			self._records.sort(key=lambda r: (not r.suspicious, r.match_time or datetime.min))
			self.layoutChanged.emit()

	def recordAt(self, row: int) -> Optional[ReplayRecord]:
		if 0 <= row < len(self._records):
			return self._records[row]
		return None

	def records(self) -> List[ReplayRecord]:
		return self._records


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
	if category:
		return category
	if team_sizes:
		return "v".join(str(x) for x in team_sizes)
	return None


def _light_suspicion_scan_sc2reader(replay) -> bool:
	try:
		unit_pos: Dict[int, Tuple[float, float, int]] = {}
		unit_owner: Dict[int, str] = {}
		player_units: Dict[str, set] = {}
		names = [str(p.name) for p in getattr(replay, 'players', []) if getattr(p, 'name', None)]
		for n in names:
			player_units[n] = set()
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
				if unit is not None:
					unit_pos.pop(unit.id, None)
					owner = unit_owner.pop(unit.id, None)
					if owner and owner in player_units:
						player_units[owner].discard(unit.id)
			elif ename == 'UnitPositionsEvent':
				for pu in getattr(e, 'positions', []) or []:
					try:
						uid = int(pu[0]); ux = float(pu[1]); uy = float(pu[2])
						unit_pos[uid] = (ux, uy, sec)
					except Exception:
						continue
		# actions
		for e in replay.events:
			sec = int(getattr(e, 'second', 0))
			name = getattr(e, 'name', '')
			p = getattr(e, 'player', None)
			pname = str(getattr(p, 'name', '')) if p and getattr(p, 'name', None) else None
			if not pname:
				continue
			if name in ('TargetUnitCommandEvent', 'AbilityTargetUnitEvent', 'RightClickEvent'):
				target = getattr(e, 'target_unit', None) or getattr(e, 'target', None)
				uid = getattr(target, 'id', None) if target is not None else None
				owner = _safe_decode(getattr(getattr(target, 'owner', None), 'name', None)) if target is not None else None
				if uid is not None and owner and owner != pname:
					pos = unit_pos.get(uid)
					if pos is None:
						continue
					x, y, tpos = pos
					N = 10; R2 = 12 * 12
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
						return True
		return False
	except Exception:
		return False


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
			suspicious = _light_suspicion_scan_sc2reader(replay)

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

	return ReplayRecord(
		file_path=path,
		match_time=match_time,
		match_type=None,
		map_name=map_name,
		player_a=player_a,
		player_b=player_b,
		result=result,
		duration=duration,
		suspicious=suspicious,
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
		self.table.doubleClicked.connect(self.on_double_click)
		self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
		self.table.setSelectionBehavior(QTableView.SelectRows)
		self.table.setSortingEnabled(False)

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

	def on_double_click(self, index: QModelIndex):
		row = index.row()
		rec = self.model.recordAt(row)
		if not rec:
			return
		dlg = ReplayViewerDialog(rec.file_path, self)
		dlg.exec()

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
					"是否可疑": "是" if r.suspicious else "否",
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
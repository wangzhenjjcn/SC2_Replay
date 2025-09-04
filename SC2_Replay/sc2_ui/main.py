import os
import sys
import traceback
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from PySide6.QtCore import Qt, QThread, Signal, QAbstractTableModel, QModelIndex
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
)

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
	player_1: Optional[str]
	player_2: Optional[str]
	result_1: Optional[str]
	result_2: Optional[str]
	duration: Optional[timedelta]
	map_name: Optional[str]

	def to_row(self) -> List[str]:
		def fmt_dt(d: Optional[datetime]) -> str:
			return d.strftime("%Y-%m-%d %H:%M:%S") if d else ""

		def fmt_td(t: Optional[timedelta]) -> str:
			if not t:
				return ""
			total_seconds = int(t.total_seconds())
			return f"{total_seconds // 60:02d}:{total_seconds % 60:02d}"

		return [
			fmt_dt(self.match_time),
			self.player_1 or "",
			self.player_2 or "",
			self.result_1 or "",
			self.result_2 or "",
			fmt_td(self.duration),
			self.map_name or "",
			self.file_path,
		]


class ReplayTableModel(QAbstractTableModel):
	HEADERS = [
		"对战时间",
		"玩家1",
		"玩家2",
		"玩家1结果",
		"玩家2结果",
		"时长",
		"地图",
		"文件",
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
			return record.to_row()[index.column()]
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

	def records(self) -> List[ReplayRecord]:
		return self._records


class ScanWorker(QThread):
	progress = Signal(int)
	message = Signal(str)
	finished_with = Signal(list)

	def __init__(self, root_dir: str):
		super().__init__()
		self.root_dir = root_dir

	def run(self):  # type: ignore[override]
		records: List[ReplayRecord] = []
		paths: List[str] = []
		for dirpath, _dirnames, filenames in os.walk(self.root_dir):
			for name in filenames:
				if name.lower().endswith(".sc2replay"):
					paths.append(os.path.join(dirpath, name))

			total = len(paths)
			for i, path in enumerate(paths, start=1):
				try:
					records.append(parse_replay(path))
					self.message.emit(f"解析成功: {os.path.basename(path)}")
				except Exception as e:
					self.message.emit(f"解析失败: {os.path.basename(path)} - {e}")
				finally:
					self.progress.emit(int(i * 100 / max(total, 1)))

		self.finished_with.emit(records)


def parse_replay(path: str) -> ReplayRecord:
	# First try sc2reader for simplicity
	if sc2reader is not None:
		try:
			replay = sc2reader.load_replay(path, load_level=2)  # details + map
			match_time = getattr(replay, "start_time", None)
			if isinstance(match_time, datetime):
				pass
			else:
				match_time = None

			players = [p for p in getattr(replay, "players", []) if getattr(p, "name", None)]
			player_1 = players[0].name if len(players) > 0 else None
			player_2 = players[1].name if len(players) > 1 else None

			winner_team = getattr(replay, "winner", None)
			result_1, result_2 = None, None
			if winner_team is not None and len(players) >= 2:
				p1_won = players[0] in winner_team.players
				p2_won = players[1] in winner_team.players
				result_1 = "胜" if p1_won else "负"
				result_2 = "胜" if p2_won else "负"

			duration = getattr(replay, "game_length", None)
			if isinstance(duration, timedelta):
				pass
			else:
				duration = None

			map_name = getattr(replay, "map_name", None)

			return ReplayRecord(
				file_path=path,
				match_time=match_time,
				player_1=player_1,
				player_2=player_2,
				result_1=result_1,
				result_2=result_2,
				duration=duration,
				map_name=map_name,
			)
		except Exception:
			# fall back below
			pass

	# Fallback: s2protocol + mpyq
	if MPQArchive is None or s2versions is None:
		raise RuntimeError("未安装 sc2reader，且 s2protocol/mpyq 不可用。请安装依赖后重试。")

	archive = MPQArchive(path)
	header = archive.header['user_data_header']
	base_build = header['ngdp']['build']
	try:
		protocol = s2versions.build(base_build)
	except Exception:
		# try nearest lower build
		best = max([b for b in s2versions.VERSIONS if b <= base_build])
		protocol = s2versions.build(best)

	# Details
	details_content = archive.read_file('replay.details')
	details = protocol.decode_replay_details(details_content)

	# Initdata for map
	init_content = archive.read_file('replay.initData')
	init_data = protocol.decode_replay_initdata(init_content)

	# Game events for duration
	game_events = protocol.decode_replay_game_events(archive.read_file('replay.game.events'))
	last_ts = 0
	for ev in game_events:
		last_ts = max(last_ts, ev['_gameloop'])
	# 16 game loops per second
	duration = timedelta(seconds=int(last_ts / 16)) if last_ts else None

	# Start time
	match_time = None
	try:
		# Some protocols embed timezone-aware timestamps
		attr = details.get('m_timeUTC') or details.get('m_timeLocalOffset')
		if attr and isinstance(attr, int):
			# Windows epoch in microseconds
			match_time = datetime.utcfromtimestamp(attr / 10000000 - 11644473600)
	except Exception:
		match_time = None

	# Players
	players = details.get('m_playerList', [])
	player_names: List[str] = []
	for p in players:
		name = p.get('m_name')
		if isinstance(name, bytes):
			try:
				name = name.decode('utf-8', errors='ignore')
			except Exception:
				name = str(name)
		player_names.append(name)

	player_1 = player_names[0] if len(player_names) > 0 else None
	player_2 = player_names[1] if len(player_names) > 1 else None

	# Results
	result_1 = result_2 = None
	try:
		# m_result: 1 = win, 2 = loss (commonly)
		res_codes = [p.get('m_result') for p in players]
		if len(res_codes) >= 2:
			result_1 = "胜" if res_codes[0] == 1 else ("负" if res_codes[0] == 2 else None)
			result_2 = "胜" if res_codes[1] == 1 else ("负" if res_codes[1] == 2 else None)
	except Exception:
		pass

	# Map name
	map_name = None
	try:
		map_name = init_data.get('m_syncLobbyState', {}).get('m_gameDescription', {}).get('m_mapFileName')
		if isinstance(map_name, bytes):
			map_name = map_name.decode('utf-8', errors='ignore')
	except Exception:
		map_name = None

	return ReplayRecord(
		file_path=path,
		match_time=match_time,
		player_1=player_1,
		player_2=player_2,
		result_1=result_1,
		result_2=result_2,
		duration=duration,
		map_name=map_name,
	)


class MainWindow(QMainWindow):
	def __init__(self):
		super().__init__()
		self.setWindowTitle("SC2 录像解析器 (Qt6)")
		self.resize(1100, 640)

		self.records: List[ReplayRecord] = []
		self.worker: Optional[ScanWorker] = None

		# Controls
		root_widget = QWidget()
		root_layout = QVBoxLayout(root_widget)

		toolbar = QHBoxLayout()
		self.dir_edit = QLineEdit()
		self.dir_edit.setPlaceholderText("选择要扫描的目录…")
		btn_browse = QPushButton("浏览…")
		btn_scan = QPushButton("扫描")
		btn_export = QPushButton("导出Excel")

		toolbar.addWidget(QLabel("目录:"))
		toolbar.addWidget(self.dir_edit, 1)
		toolbar.addWidget(btn_browse)
		toolbar.addWidget(btn_scan)
		toolbar.addWidget(btn_export)

		self.table = QTableView()
		self.model = ReplayTableModel(self.records)
		self.table.setModel(self.model)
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
		directory = QFileDialog.getExistingDirectory(self, "选择目录", os.path.expanduser("~"))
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
		self.model.setRecords(self.records)

		self.worker = ScanWorker(dir_path)
		self.worker.progress.connect(lambda p: self.statusBar().showMessage(f"进度: {p}%"))
		self.worker.message.connect(lambda m: self.statusBar().showMessage(m))
		self.worker.finished_with.connect(self.on_scan_finished)
		self.worker.start()

	def on_scan_finished(self, records: List[ReplayRecord]):
		self.records = records
		self.model.setRecords(records)
		self.statusBar().showMessage(f"完成。共 {len(records)} 个录像")

	def on_export(self):
		if not self.records:
			QMessageBox.information(self, "提示", "无数据可导出")
			return
		path, _ = QFileDialog.getSaveFileName(self, "导出为Excel", os.path.join(os.path.expanduser("~"), "sc2_replays.xlsx"), "Excel 文件 (*.xlsx)")
		if not path:
			return
		try:
			rows = [
				{
					"对战时间": r.to_row()[0],
					"玩家1": r.to_row()[1],
					"玩家2": r.to_row()[2],
					"玩家1结果": r.to_row()[3],
					"玩家2结果": r.to_row()[4],
					"时长": r.to_row()[5],
					"地图": r.to_row()[6],
					"文件": r.to_row()[7],
				}
				for r in self.records
			]
			df = pd.DataFrame(rows)
			df.to_excel(path, index=False)
			self.statusBar().showMessage(f"已导出: {path}")
		except Exception as e:
			traceback.print_exc()
			QMessageBox.critical(self, "导出失败", str(e))


def run():
	app = QApplication(sys.argv)
	win = MainWindow()
	win.show()
	sys.exit(app.exec()) 
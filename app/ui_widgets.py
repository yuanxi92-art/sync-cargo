# -*- coding: utf-8 -*-
"""界面通用控件：表格编辑器、表单小工具。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                               QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)


def lab(text, tip=""):
    w = QLabel(text)
    if tip:
        w.setToolTip(tip)
    return w


def edit(text="", placeholder="", ph="", width=None):
    w = QLineEdit(str(text or ""))
    tip = placeholder or ph
    if tip:
        w.setPlaceholderText(tip)
    if width:
        w.setMinimumWidth(int(width))
    return w


def combo(pairs, current=None):
    """pairs 支持 (值, 文字) 或 (值, 文字, 提示) 两种写法。"""
    w = QComboBox()
    for item in pairs or []:
        if isinstance(item, dict):
            value, text = item.get("value"), item.get("label") or item.get("text")
            tip = item.get("tip") or ""
        else:
            item = tuple(item)
            value, text = item[0], item[1]
            tip = item[2] if len(item) > 2 else ""
        w.addItem(str(text), value)
        if tip:
            w.setItemData(w.count() - 1, tip, Qt.ToolTipRole)
    if current is not None:
        set_combo(w, current)
    return w


def set_combo(w, value):
    idx = w.findData(value)
    if idx < 0:
        idx = w.findText(str(value))
    if idx >= 0:
        w.setCurrentIndex(idx)


def spin(value=0, minimum=0, maximum=999999, suffix=""):
    w = QSpinBox()
    w.setRange(minimum, maximum)
    w.setValue(int(value or 0))
    if suffix:
        w.setSuffix(suffix)
    return w


def check(text, checked=False):
    w = QCheckBox(text)
    w.setChecked(bool(checked))
    return w


def form(parent=None, spacing=6):
    f = QFormLayout(parent)
    f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
    f.setHorizontalSpacing(12)
    f.setVerticalSpacing(spacing)
    return f


class TableEditor(QWidget):
    """带增删上下移的表格编辑器；列定义见 specs。

    specs: [{"key","label","kind":text|check|combo|int,"options":[(v,t)],"width":120}]
    """

    def __init__(self, specs, height=180, parent=None):
        super().__init__(parent)
        self.specs = specs
        self.tbl = QTableWidget(0, len(specs), self)
        self.tbl.setHorizontalHeaderLabels([s["label"] for s in specs])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        hh = self.tbl.horizontalHeader()
        for i, s in enumerate(specs):
            hh.setSectionResizeMode(i, QHeaderView.Interactive)
            self.tbl.setColumnWidth(i, int(s.get("width") or 120))
        hh.setStretchLastSection(True)
        self.tbl.setMinimumHeight(height)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_add = QPushButton("新增行")
        self.btn_del = QPushButton("删除选中")
        self.btn_up = QPushButton("上移")
        self.btn_down = QPushButton("下移")
        self.btn_clear = QPushButton("清空")
        for b in (self.btn_add, self.btn_del, self.btn_up, self.btn_down, self.btn_clear):
            b.setMinimumWidth(72)
            bar.addWidget(b)
        bar.addStretch(1)
        self.btn_add.clicked.connect(lambda: self.add_row())
        self.btn_del.clicked.connect(self.remove_selected)
        self.btn_up.clicked.connect(lambda: self.move_selected(-1))
        self.btn_down.clicked.connect(lambda: self.move_selected(1))
        self.btn_clear.clicked.connect(self.clear_rows)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(self.tbl)
        lay.addLayout(bar)

    # ---------------------------------------------------------- 行操作
    def add_row(self, values=None, row=None):
        values = values or {}
        if row is None:
            row = self.tbl.rowCount()
            self.tbl.insertRow(row)
        for i, s in enumerate(self.specs):
            key = s["key"]
            kind = s.get("kind", "text")
            val = values.get(key, s.get("default", ""))
            if kind == "check":
                item = QTableWidgetItem()
                item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                item.setCheckState(Qt.Checked if val else Qt.Unchecked)
                self.tbl.setItem(row, i, item)
            elif kind == "combo":
                w = combo(s.get("options") or [], val if val not in (None, "") else None)
                self.tbl.setCellWidget(row, i, w)
            elif kind == "int":
                w = spin(int(val or 0))
                self.tbl.setCellWidget(row, i, w)
            else:
                self.tbl.setItem(row, i, QTableWidgetItem("" if val is None else str(val)))
        return row

    def remove_selected(self):
        rows = sorted({i.row() for i in self.tbl.selectedIndexes()}, reverse=True)
        if not rows and self.tbl.currentRow() >= 0:
            rows = [self.tbl.currentRow()]
        for r in rows:
            self.tbl.removeRow(r)

    def move_selected(self, delta):
        r = self.tbl.currentRow()
        if r < 0:
            return
        target = r + delta
        if not (0 <= target < self.tbl.rowCount()):
            return
        data = self.rows()
        data[r], data[target] = data[target], data[r]
        self.set_rows(data)
        self.tbl.selectRow(target)

    def clear_rows(self):
        self.tbl.setRowCount(0)

    # ---------------------------------------------------------- 数据
    def set_rows(self, rows):
        self.tbl.setRowCount(0)
        for r in rows or []:
            self.add_row(r if isinstance(r, dict) else {})

    def rows(self):
        out = []
        for r in range(self.tbl.rowCount()):
            item = {}
            empty = True
            for i, s in enumerate(self.specs):
                kind = s.get("kind", "text")
                key = s["key"]
                if kind == "check":
                    cell = self.tbl.item(r, i)
                    val = bool(cell and cell.checkState() == Qt.Checked)
                    item[key] = val
                    if val:
                        empty = False
                elif kind == "combo":
                    w = self.tbl.cellWidget(r, i)
                    val = w.currentData() if isinstance(w, QComboBox) else ""
                    item[key] = val
                elif kind == "int":
                    w = self.tbl.cellWidget(r, i)
                    val = w.value() if isinstance(w, QSpinBox) else 0
                    item[key] = val
                else:
                    cell = self.tbl.item(r, i)
                    val = cell.text().strip() if cell else ""
                    item[key] = val
                if kind != "check" and str(item.get(key, "")).strip() not in ("", "0"):
                    empty = False
            if not empty:
                out.append(item)
        return out

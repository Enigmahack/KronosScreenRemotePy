"""Standalone Kronos surface layout and local interactions."""
import os
from pathlib import Path
import sys

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionSlider

from Views.kronos_perf_surface import KronosPerfSurface

app = QApplication.instance() or QApplication([])
window = KronosPerfSurface()
window.show()
app.processEvents()

assert len(window.knobs) == 8
assert [len(row) for row in window.main_buttons] == [8, 8]
assert [len(column) for column in window.left_buttons] == [4, 5]
assert len(window.right_buttons) == 3 and len(window.sliders) == 9
for row in window.main_buttons:
    assert all((b.width(), b.height(), b.text()) == (82, 16, "") for b in row)
for b in window.left_buttons[0] + window.left_buttons[1] + window.right_buttons:
    assert (b.width(), b.height(), b.text()) == (34, 16, "")
assert [b.y() for b in window.main_buttons[0]] == [150] * 8
assert [b.y() for b in window.main_buttons[1]] == [195] * 8
assert all(row[i + 1].x() - row[i].x() - row[i].width() == 1
           for row in window.main_buttons for i in range(7))
assert [b.y() for b in window.left_buttons[0]] == [150, 195, 240, 330]
assert [b.y() for b in window.left_buttons[1]] == [150, 195, 240, 285, 330]
assert [b.y() for b in window.right_buttons] == [105, 150, 195]
assert [b.x() for b in (window.left_buttons[0][0], window.left_buttons[1][0])] == [250, 310]
assert window.main_buttons[0][0].x() - (
    window.left_buttons[1][0].x() + window.left_buttons[1][0].width()
) == 32
assert all(s.y() == 240 and s.width() == 48 and s.height() == 230 for s in window.sliders)
assert [[label.text() for label in row] for row in window.knob_labels] == [
    ["PAN", "EQ TRIM", "LOW EQ", "MID FREQ", "MID GAIN", "HIGH EQ", "FX SEND 1", "FX SEND 2"],
    ["CUTOFF", "RESONANCE", "EG INT", "EG RELEASE", "USER 1", "USER 2", "USER 3", "USER 4"],
]
assert [[label.text() for label in row] for row in window.mode_labels] == [
    ["MIX PLAY/MUTE", "KARMA SCENES"],
    ["MIX SELECT", "KARMA SWITCHES"],
    ["MIX VOLUMES", "KARMA CONTROLS"],
]
assert [label.text() for label in window.slider_labels] == [
    "1/9", "2/10", "3/11", "4/12", "5/13", "6/14", "7/15", "8/16", "MASTER",
]
assert [label.text() for label in window.right_labels] == [
    "MIXER\nKNOBS", "RESET\nCONTROLS", "SOLO",
]
assert window.control_assign_label.text() == "CONTROL\nASSIGN"
assert window.karma_label.text() == "KARMA"
assert window.karma_label.geometry().right() < window.left_buttons[0][0].x()
assert window.karma_label.geometry().center().y() == window.left_buttons[0][0].geometry().center().y()
assert window.karma_label.x() - window.sceneRect().left() == 20
assert window.sceneRect().right() - (window.slider_labels[-1].x() + window.slider_labels[-1].width()) == 20
assert [[label.text() for label in row] for row in window.left_labels] == [
    ["ON/OFF", "LATCH", "MODULE\nCONTROL", "LINKED", "DRUM\nTRACK"],
    ["TIMBRE/\nTRACK", "AUDIO", "EXT", "RT KNOBS/\nKARMA", "TONE ADJ/\nEQ"],
]
for column in range(2):
    for row in range(5):
        label = window.left_labels[column][row]
        if column == 0 and row == 3:
            assert label.buddy() is None and label.y() == 286
        else:
            index = row - 1 if column == 0 and row > 3 else row
            button = window.left_buttons[column][index]
            assert label.geometry().bottom() < button.y()
            assert label.buddy() is button
            assert button.accessibleName() == label.text().replace("\n", " ")
for label, button in zip(window.right_labels, window.right_buttons):
    assert label.geometry().center().x() == button.geometry().center().x()
    assert label.geometry().bottom() < button.y()
    assert label.buddy() is button and button.accessibleName() == label.text().replace("\n", " ")
assert window.sceneRect().height() - (window.slider_labels[0].y() + window.slider_labels[0].height()) == 22
for i, knob in enumerate(window.knobs):
    for row in window.knob_labels:
        assert row[i].geometry().center().x() == knob.geometry().center().x()
        assert row[i].geometry().bottom() < knob.y()
for i, slider in enumerate(window.sliders):
    assert window.slider_labels[i].geometry().center().x() == slider.geometry().center().x()
    assert window.slider_labels[i].y() > slider.geometry().bottom()
for i, row in enumerate(window.mode_labels):
    assert row[0].y() == row[1].y()
    assert row[0].x() == window.mode_labels[0][0].x()
    assert row[1].x() == window.mode_labels[0][1].x()
    assert row[1].x() == window.main_buttons[0][4].x()
    assert all(label.fontMetrics().horizontalAdvance(label.text()) <= label.width() for label in row)
    if i < 2:
        assert row[0].geometry().bottom() < window.main_buttons[i][0].y()
    else:
        assert row[0].y() > window.main_buttons[1][0].geometry().bottom()
option = QStyleOptionSlider()
window.sliders[0].initStyleOption(option)
assert window.sliders[0].style().subControlRect(
    QStyle.CC_Slider, option, QStyle.SC_SliderHandle, window.sliders[0]
).width() == 48
for i, knob in enumerate(window.knobs):
    button = window.main_buttons[0][i]
    assert knob.geometry().center().x() == button.geometry().center().x()
    assert window.sliders[i].geometry().center().x() == button.geometry().center().x()
assert window.sliders[8].geometry().center().x() == window.right_buttons[0].geometry().center().x()
assert all(window.sliders[i + 1].x() - window.sliders[i].x() == 83 for i in range(8))
assert (window.knobs[0].x() + window.knobs[-1].x()
        + window.knobs[0].width()) == 1415

button = window.main_buttons[0][0]
events = []
button.pressed.connect(lambda: events.append("pressed"))
button.released.connect(lambda: events.append("released"))
pos = window.mapFromScene(button.geometry().center())
QTest.mousePress(window.viewport(), Qt.LeftButton, pos=pos)
assert button.isDown() and events == ["pressed"]
QTest.mouseRelease(window.viewport(), Qt.LeftButton, pos=pos)
assert not button.isDown() and events == ["pressed", "released"]

knob = window.knobs[0]
pos = window.mapFromScene(knob.geometry().center())
QTest.mousePress(window.viewport(), Qt.LeftButton, pos=pos)
QTest.mouseMove(window.viewport(), pos - QPoint(0, 20))
QTest.mouseRelease(window.viewport(), Qt.LeftButton, pos=pos - QPoint(0, 20))
assert knob.value() > 0
slider = window.sliders[0]
slider.setFocus()
QTest.keyClick(slider, Qt.Key_Up)
assert slider.value() > slider.minimum()

window.resize(708, 214)
app.processEvents()
assert 0 < window.transform().m11() <= 0.5
window.close()
print("Kronos performance surface OK")

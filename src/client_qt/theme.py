"""Design tokens + QSS for the PySide6 UI (dark / light / system)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication

DARK = {
    "bg": "#0c0d18", "nav": "#121222", "card": "#1a1b2e",
    "card2": "#22233c", "input": "#262741", "border": "#32334f",
    "text": "#f2f2f8", "muted": "#9a9cb4", "pink": "#f24d8d",
    "pink_hover": "#ff6fa5", "pink_soft": "#3a2033",
    "danger_bg": "#3d2226", "danger_hover": "#4d2a2e",
    "green": "#35c26e", "amber": "#f5a623", "red": "#f0564f",
}
LIGHT = {
    "bg": "#eceef5", "nav": "#ffffff", "card": "#ffffff",
    "card2": "#f3f4fa", "input": "#eef0f7", "border": "#d8dbe8",
    "text": "#191a2b", "muted": "#6b6f86", "pink": "#f24d8d",
    "pink_hover": "#ff6fa5", "pink_soft": "#ffe3ee",
    "danger_bg": "#ffe1e1", "danger_hover": "#ffd0d0",
    "green": "#1e9e57", "amber": "#c77f0a", "red": "#d63d38",
}


def system_is_dark() -> bool:
    scheme = QGuiApplication.styleHints().colorScheme()
    return scheme != Qt.ColorScheme.Light


def tokens_for(mode: str) -> dict:
    if mode == "light":
        return LIGHT
    if mode == "system":
        return DARK if system_is_dark() else LIGHT
    return DARK


def build_qss(t: dict) -> str:
    return f"""
* {{ font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
     font-size: 13px; color: {t['text']}; }}
QMainWindow, QWidget#Root {{ background: {t['bg']}; }}
QWidget#Nav {{ background: {t['nav']}; border-right: 1px solid {t['border']}; }}
QWidget#StatusBar {{ background: {t['nav']};
                      border-top: 1px solid {t['border']}; }}
QLabel#Logo {{ font-size: 21px; font-weight: 700; }}
QLabel#LogoMark {{ font-size: 30px; font-weight: 700; color: {t['pink']}; }}
QLabel#Muted, QLabel[muted="true"] {{ color: {t['muted']}; }}
QLabel#PageTitle {{ font-size: 26px; font-weight: 700; }}
QLabel#SectionTitle {{ font-size: 16px; font-weight: 700; }}
QLabel#StatValue {{ font-size: 20px; font-weight: 700; }}
QLabel#Badge {{ background: {t['input']}; color: {t['muted']};
                border-radius: 10px; padding: 3px 10px; font-weight: 600; }}
QLabel#BadgeInUse {{ background: {t['pink_soft']}; color: {t['pink']};
                     border-radius: 10px; padding: 3px 10px; font-weight: 700; }}
QFrame#Card {{ background: {t['card']}; border: 1px solid {t['border']};
               border-radius: 16px; }}
QFrame#InnerCard {{ background: {t['card2']};
                    border: 1px solid {t['border']}; border-radius: 12px; }}
QFrame#InnerCard[selected="true"] {{ background: {t['pink_soft']};
                                     border-color: {t['pink']}; }}
QFrame#DeployPanel {{ background: {t['card2']};
                      border: 1px solid {t['pink']}; border-radius: 14px; }}
QPushButton {{ background: {t['card2']}; border: 1px solid {t['border']};
               border-radius: 10px; padding: 8px 16px; min-height: 20px; }}
QPushButton:hover {{ background: {t['input']}; }}
QPushButton:pressed {{ background: {t['pink_soft']}; }}
QPushButton:disabled {{ color: {t['muted']}; background: {t['card']}; }}
QPushButton#Primary {{ background: {t['pink']}; color: #ffffff;
                       border: none; font-weight: 700; }}
QPushButton#Primary:hover {{ background: {t['pink_hover']}; }}
QPushButton#Primary:disabled {{ background: {t['border']}; color: {t['muted']}; }}
QPushButton#Danger {{ background: {t['danger_bg']}; color: {t['red']};
                      border: none; }}
QPushButton#Danger:hover {{ background: {t['danger_hover']}; }}
QPushButton#NavBtn {{ background: transparent; border: none;
                      border-radius: 12px; text-align: left;
                      padding: 12px 16px; font-size: 15px;
                      color: {t['muted']}; }}
QPushButton#NavBtn:hover {{ background: {t['card2']}; }}
QPushButton#NavBtn:checked {{ background: {t['pink_soft']};
                              color: {t['pink']}; font-weight: 700; }}
QPushButton#SegBtn {{ background: {t['input']}; border: 1px solid {t['border']};
                      border-radius: 0px; padding: 9px 18px; }}
QPushButton#SegBtn:first {{ border-top-left-radius: 12px;
                            border-bottom-left-radius: 12px; }}
QPushButton#SegBtn:last {{ border-top-right-radius: 12px;
                           border-bottom-right-radius: 12px; }}
QPushButton#SegBtn:checked {{ background: {t['pink']}; color: #ffffff;
                              border-color: {t['pink']}; font-weight: 700; }}
QPushButton#SegBtn:disabled {{ color: {t['muted']}; }}
QPushButton#PresetBtn {{ padding: 12px 10px; border-radius: 12px;
                         font-size: 14px; }}
QPushButton#PresetBtn:checked {{ background: {t['pink']}; color: #ffffff;
                                 border-color: {t['pink']}; font-weight: 700; }}
QPushButton#StartBtn {{ background: {t['pink']}; color: #ffffff; border: none;
                        border-radius: 14px; font-size: 17px;
                        font-weight: 700; padding: 16px; }}
QPushButton#StartBtn:hover {{ background: {t['pink_hover']}; }}
QPushButton#StartBtn:disabled {{ background: {t['border']};
                                 color: {t['muted']}; }}
QLineEdit, QComboBox {{ background: {t['input']};
                        border: 1px solid {t['border']}; border-radius: 10px;
                        padding: 8px 12px; min-height: 20px; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {t['pink']}; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox QAbstractItemView {{ background: {t['card']};
                               border: 1px solid {t['border']};
                               selection-background-color: {t['pink_soft']};
                               selection-color: {t['text']}; outline: none; }}
QSlider::groove:horizontal {{ height: 6px; border-radius: 3px;
                              background: {t['input']}; }}
QSlider::sub-page:horizontal {{ background: {t['pink']}; border-radius: 3px; }}
QSlider::handle:horizontal {{ width: 18px; height: 18px; margin: -6px 0;
                              border-radius: 9px; background: {t['pink']}; }}
QSlider::handle:horizontal:hover {{ background: {t['pink_hover']}; }}
QCheckBox {{ spacing: 10px; }}
QCheckBox::indicator {{ width: 20px; height: 20px; border-radius: 6px;
                        border: 1px solid {t['border']};
                        background: {t['input']}; }}
QCheckBox::indicator:checked {{ background: {t['pink']};
                                border-color: {t['pink']}; }}
QTabWidget::pane {{ border: none; background: transparent; }}
QTabBar::tab {{ background: {t['input']}; color: {t['muted']};
                padding: 10px 26px; border: 1px solid {t['border']};
                border-bottom: none; }}
QTabBar::tab:first {{ border-top-left-radius: 12px; }}
QTabBar::tab:last {{ border-top-right-radius: 12px; }}
QTabBar::tab:selected {{ background: {t['pink']}; color: #ffffff;
                         font-weight: 700; }}
QPlainTextEdit {{ background: {t['input']}; border: 1px solid {t['border']};
                  border-radius: 12px; padding: 10px;
                  font-family: Consolas, monospace; font-size: 12px; }}
QProgressBar {{ background: {t['input']}; border: none; border-radius: 5px;
                height: 10px; text-align: center; color: transparent; }}
QProgressBar::chunk {{ background: {t['pink']}; border-radius: 5px; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {t['border']};
                               border-radius: 5px; min-height: 40px; }}
QScrollBar::handle:vertical:hover {{ background: {t['pink']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QMessageBox {{ background: {t['card']}; }}
QDialog {{ background: {t['card']}; }}
"""

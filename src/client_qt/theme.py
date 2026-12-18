"""Design tokens + QSS for the PySide6 UI (dark only).

Professional-audio-workstation direction, implemented independently:
charcoal dark theme, thin slider tracks with
light handles, status pills, and the brand pink kept sparing (primary
actions / start / in-use badge only -- never as a flood fill for nav,
tabs, segments or presets).

Design-reference attribution: see UI_MIGRATION.md
("设计参考与归属"). No third-party code or assets are used here.
"""

from __future__ import annotations

# Charcoal workstation dark: near-black surfaces, white text, gray
# muted text, pink only as an accent.
DARK = {
    "bg": "#161616", "nav": "#1a1a1a", "card": "#1e1e1e",
    "card2": "#242424", "input": "#2a2a2a", "border": "#303030",
    "text": "#f5f5f5", "muted": "#9a9a9a", "pink": "#f24d8d",
    "pink_hover": "#ff6fa5", "pink_soft": "#33202a",
    "selected": "#2e2e2e",          # nav / segment / tab selected pill
    "slider_fill": "#b5b5b5",       # filled portion: light, not pink
    "slider_track": "#333333",
    "handle": "#ffffff", "handle_border": "#5a5a5a",
    "danger_bg": "#332222", "danger_hover": "#402a2a",
    "green": "#35c26e", "amber": "#f5a623", "red": "#f0564f",
}


def tokens_for(mode: str = "dark") -> dict:
    """Dark only; ``mode`` kept for caller compatibility, ignored."""
    return DARK


def build_qss(t: dict) -> str:
    return f"""
* {{ font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
     font-size: 12px; color: {t['text']}; }}
QMainWindow, QWidget#Root {{ background: {t['bg']}; }}
QWidget#Nav {{ background: {t['nav']}; border-right: 1px solid {t['border']}; }}
QWidget#StatusBar {{ background: {t['nav']};
                      border-top: 1px solid {t['border']}; }}
QLabel#Logo {{ font-size: 14px; font-weight: 700; letter-spacing: 1px; }}
QLabel#LogoMark {{ font-size: 20px; font-weight: 700; color: {t['pink']}; }}
QLabel#Muted, QLabel[muted="true"] {{ color: {t['muted']}; }}
QLabel#Small {{ font-size: 11px; color: {t['muted']}; }}
QLabel#ConsoleTitle {{ font-size: 15px; font-weight: 700; }}
QLineEdit#ParamValue {{ background: transparent; border: none; padding: 0;
                        min-height: 14px; font-family: Consolas, monospace;
                        font-weight: 700; }}
QLineEdit#ParamValue:focus {{ background: {t['input']};
                              border: 1px solid {t['pink']}; }}
QPushButton#NotesToggle {{ background: transparent; border: none;
                           text-align: left; padding: 3px 0;
                           color: {t['muted']}; }}
QLabel#PageTitle {{ font-size: 15px; font-weight: 700; }}
QLabel#SectionTitle {{ font-size: 12px; font-weight: 700;
                       letter-spacing: 0px; color: {t['text']}; }}
QLabel#StatValue {{ font-size: 13px; font-family: Consolas, monospace; font-weight: 700; }}
QLabel#StatName {{ font-size: 11px; letter-spacing: 1px;
                   color: {t['muted']}; }}
QLabel#MeterDb {{ font-family: Consolas, "Microsoft YaHei UI", monospace;
                  font-size: 12px; color: {t['muted']}; }}
QLabel#Badge {{ background: {t['card2']}; color: {t['muted']};
                border: 1px solid {t['border']};
                border-radius: 9px; padding: 2px 9px;
                font-size: 11px; font-weight: 600; }}
QLabel#BadgeInUse {{ background: {t['pink_soft']}; color: {t['pink']};
                     border: 1px solid {t['pink_soft']};
                     border-radius: 9px; padding: 2px 9px;
                     font-size: 11px; font-weight: 700; }}
QFrame#Card {{ background: {t['card']}; border: 1px solid {t['border']};
               border-radius: 12px; }}
QFrame#InnerCard {{ background: {t['card2']};
                    border: 1px solid {t['border']}; border-radius: 10px; }}
QFrame#InnerCard[selected="true"] {{ background: {t['pink_soft']};
                                     border-color: {t['pink']}; }}
QFrame#StatusPill {{ background: {t['card2']};
                     border: 1px solid {t['border']};
                     border-radius: 14px; }}
QFrame#DeployPanel {{ background: {t['card2']};
                      border: 1px solid {t['border']}; border-radius: 12px; }}
QPushButton {{ background: {t['card2']}; border: 1px solid {t['border']};
               border-radius: 8px; padding: 5px 11px; min-height: 16px; }}
QPushButton:hover {{ background: {t['input']}; }}
QPushButton:pressed {{ background: {t['selected']}; }}
QPushButton:disabled {{ color: {t['muted']}; background: {t['card']}; }}
QPushButton#Primary {{ background: {t['pink']}; color: #ffffff;
                       border: none; font-weight: 700; }}
QPushButton#Primary:hover {{ background: {t['pink_hover']}; }}
QPushButton#Primary:disabled {{ background: {t['border']}; color: {t['muted']}; }}
QPushButton#Danger {{ background: {t['danger_bg']}; color: {t['red']};
                      border: none; }}
QPushButton#Danger:hover {{ background: {t['danger_hover']}; }}
QPushButton#NavBtn {{ background: transparent; border: none;
                      border-left: 3px solid transparent;
                      border-radius: 8px; text-align: left;
                      padding: 8px 10px 8px 9px; font-size: 13px;
                      color: {t['muted']}; }}
QPushButton#NavBtn:hover {{ background: {t['card2']}; color: {t['text']};
                            border-left: 3px solid {t['muted']}; }}
QPushButton#NavBtn:checked {{ background: {t['selected']};
                              color: {t['text']}; font-weight: 700;
                              border-left: 3px solid {t['pink']}; }}
QPushButton#NavBtn:checked:hover {{ background: {t['input']}; }}
QPushButton#ModeSeg {{ background: {t['input']};
                      border: 1px solid {t['border']};
                      padding: 7px 4px; font-size: 12px;
                      color: {t['muted']}; }}
QPushButton#ModeSeg:checked {{ background: {t['pink']};
                              color: white; font-weight: 700;
                              border-color: {t['pink']}; }}
QPushButton#ModeSeg:disabled {{ color: {t['border']}; }}
QPushButton#ModeCard {{ background: {t['input']};
                      border: 1px solid {t['border']};
                      border-radius: 12px; padding: 14px 8px;
                      font-size: 15px; color: {t['muted']}; }}
QPushButton#ModeCard:checked {{ background: {t['selected']};
                              color: {t['pink']}; font-weight: 700;
                              border: 2px solid {t['pink']}; }}
QPushButton#ModeCard:disabled {{ color: {t['border']}; }}
QPushButton#PageTab {{ background: transparent; border: none;
                      border-bottom: 3px solid transparent;
                      padding: 8px 18px; font-size: 14px;
                      color: {t['muted']}; }}
QPushButton#PageTab:checked {{ background: {t['selected']};
                              color: {t['text']}; font-weight: 700;
                              border-bottom: 3px solid {t['pink']}; }}
QPushButton#PageTab:disabled {{ color: {t['border']}; }}
QLabel#NavStatusHead {{ font-size: 11px; font-weight: 700;
                        letter-spacing: 1px; color: {t['muted']}; }}
QLabel#NavStatusValue {{ font-size: 12px; color: {t['text']}; }}
QPushButton#SegBtn {{ background: {t['input']}; border: 1px solid {t['border']};
                      border-radius: 0px; padding: 5px 12px;
                      color: {t['muted']}; }}
QPushButton#SegBtn:first {{ border-top-left-radius: 9px;
                            border-bottom-left-radius: 9px; }}
QPushButton#SegBtn:last {{ border-top-right-radius: 9px;
                           border-bottom-right-radius: 9px; }}
QPushButton#SegBtn:checked {{ background: {t['selected']};
                              color: {t['text']};
                              border-color: {t['border']};
                              font-weight: 700; }}
QPushButton#SegBtn:disabled {{ color: {t['muted']}; }}
QPushButton#PresetBtn {{ padding: 6px 6px; border-radius: 10px;
                         font-size: 13px; color: {t['muted']}; }}
QPushButton#PresetBtn:hover {{ color: {t['text']}; }}
QPushButton#PresetBtn:checked {{ background: {t['selected']};
                                 color: {t['text']};
                                 border-color: {t['pink']};
                                 font-weight: 700; }}
QPushButton#StartBtn {{ background: {t['pink']}; color: #ffffff; border: none;
                        border-radius: 12px; font-size: 16px;
                        font-weight: 700; padding: 9px; }}
QPushButton#StartBtn:hover {{ background: {t['pink_hover']}; }}
QPushButton#StartBtn:disabled {{ background: {t['border']};
                                 color: {t['muted']}; }}
QLineEdit, QComboBox {{ background: {t['input']};
                        border: 1px solid {t['border']}; border-radius: 8px;
                        padding: 5px 8px; min-height: 16px; }}
QLineEdit:focus, QComboBox:focus {{ border-color: {t['pink']}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{ background: {t['card']};
                               border: 1px solid {t['border']};
                               selection-background-color: {t['selected']};
                               selection-color: {t['text']}; outline: none; }}
QSlider::groove:horizontal {{ height: 4px; border-radius: 2px;
                              background: {t['slider_track']}; }}
QSlider::sub-page:horizontal {{ background: {t['slider_fill']};
                                border-radius: 2px; }}
QSlider::handle:horizontal {{ width: 13px; height: 13px; margin: -5px 0;
                              border-radius: 8px; background: {t['handle']};
                              border: 1px solid {t['handle_border']}; }}
QSlider::handle:horizontal:hover {{ border-color: {t['pink']}; }}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; border-radius: 5px;
                        border: 1px solid {t['border']};
                        background: {t['input']}; }}
QCheckBox::indicator:checked {{ background: {t['pink']};
                                border-color: {t['pink']}; }}
QTabWidget::pane {{ border: none; background: transparent; }}
QTabBar::tab {{ background: transparent; color: {t['muted']};
                padding: 5px 16px; border: 1px solid transparent;
                border-bottom: none; }}
QTabBar::tab:first {{ border-top-left-radius: 10px; }}
QTabBar::tab:last {{ border-top-right-radius: 10px; }}
QTabBar::tab:hover {{ color: {t['text']}; }}
QTabBar::tab:selected {{ background: {t['card2']}; color: {t['text']};
                         border-color: {t['border']}; font-weight: 700; }}
QPlainTextEdit {{ background: {t['input']}; border: 1px solid {t['border']};
                  border-radius: 10px; padding: 8px;
                  font-family: Consolas, monospace; font-size: 12px; }}
QProgressBar {{ background: {t['input']}; border: none; border-radius: 3px;
                height: 6px; text-align: center; color: transparent; }}
QProgressBar::chunk {{ background: {t['pink']}; border-radius: 3px; }}
QProgressBar#LevelMeter {{ background: {t['slider_track']};
                           border-radius: 3px; height: 6px; }}
QProgressBar#LevelMeter::chunk {{ background: {t['green']};
                                  border-radius: 3px; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {t['border']};
                               border-radius: 4px; min-height: 40px; }}
QScrollBar::handle:vertical:hover {{ background: {t['muted']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QMessageBox {{ background: {t['card']}; }}
QDialog {{ background: {t['card']}; }}
"""

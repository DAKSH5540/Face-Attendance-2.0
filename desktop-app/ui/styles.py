# """
# Centralized stylesheet definitions for the Face Attendance desktop app.
# Uses a modern dark theme with accent colors.
# """

# # -- Color Palette --
# COLORS = {
#     "bg_primary": "#1a1a2e",
#     "bg_secondary": "#16213e",
#     "bg_card": "#0f3460",
#     "accent": "#e94560",
#     "accent_hover": "#ff6b81",
#     "text_primary": "#eaeaea",
#     "text_secondary": "#a0a0b0",
#     "text_muted": "#6c6c80",
#     "input_bg": "#1f2b47",
#     "input_border": "#2a3a5c",
#     "input_focus_border": "#e94560",
#     "success": "#2ecc71",
#     "error": "#e74c3c",
#     "border_radius": "8px",
# }

# # -- Global App Stylesheet --
# GLOBAL_STYLE = f"""
#     QMainWindow {{
#         background-color: {COLORS['bg_primary']};
#     }}
#     QWidget {{
#         font-family: 'Segoe UI', 'Helvetica Neue', Arial, sans-serif;
#         font-size: 14px;
#         color: {COLORS['text_primary']};
#     }}
#     QLabel {{
#         color: {COLORS['text_primary']};
#     }}
# """

# # -- Login Window --
# LOGIN_WINDOW_STYLE = f"""
#     QWidget#loginContainer {{
#         background-color: {COLORS['bg_secondary']};
#         border-radius: 16px;
#         border: 1px solid {COLORS['input_border']};
#     }}
#     QLabel#titleLabel {{
#         font-size: 28px;
#         font-weight: bold;
#         color: {COLORS['text_primary']};
#     }}
#     QLabel#subtitleLabel {{
#         font-size: 14px;
#         color: {COLORS['text_secondary']};
#     }}
#     QLabel#errorLabel {{
#         font-size: 12px;
#         color: {COLORS['error']};
#         padding: 4px 0px;
#     }}
#     QLineEdit {{
#         background-color: {COLORS['input_bg']};
#         border: 1px solid {COLORS['input_border']};
#         border-radius: {COLORS['border_radius']};
#         padding: 12px 16px;
#         font-size: 14px;
#         color: {COLORS['text_primary']};
#         selection-background-color: {COLORS['accent']};
#     }}
#     QLineEdit:focus {{
#         border: 1px solid {COLORS['input_focus_border']};
#     }}
#     QLineEdit::placeholder {{
#         color: {COLORS['text_muted']};
#     }}
#     QPushButton#loginButton {{
#         background-color: {COLORS['accent']};
#         color: white;
#         border: none;
#         border-radius: {COLORS['border_radius']};
#         padding: 12px 24px;
#         font-size: 15px;
#         font-weight: bold;
#     }}
#     QPushButton#loginButton:hover {{
#         background-color: {COLORS['accent_hover']};
#     }}
#     QPushButton#loginButton:pressed {{
#         background-color: {COLORS['accent']};
#     }}
#     QPushButton#loginButton:disabled {{
#         background-color: {COLORS['text_muted']};
#     }}
# """

# # -- Dashboard Window --
# DASHBOARD_STYLE = f"""
#     QWidget#sidebar {{
#         background-color: {COLORS['bg_secondary']};
#         border-right: 1px solid {COLORS['input_border']};
#     }}
#     QLabel#welcomeLabel {{
#         font-size: 22px;
#         font-weight: bold;
#         color: {COLORS['text_primary']};
#         padding: 16px;
#     }}
#     QLabel#sidebarTitle {{
#         font-size: 11px;
#         font-weight: bold;
#         color: {COLORS['text_muted']};
#         padding: 16px 16px 8px 16px;
#         text-transform: uppercase;
#         letter-spacing: 1px;
#     }}
#     QPushButton.navButton {{
#         background-color: transparent;
#         color: {COLORS['text_secondary']};
#         border: none;
#         border-radius: 6px;
#         padding: 10px 16px;
#         font-size: 14px;
#         text-align: left;
#     }}
#     QPushButton.navButton:hover {{
#         background-color: {COLORS['bg_card']};
#         color: {COLORS['text_primary']};
#     }}
#     QPushButton.navButton:checked {{
#         background-color: {COLORS['accent']};
#         color: white;
#     }}
#     QWidget#contentArea {{
#         background-color: {COLORS['bg_primary']};
#     }}
#     QLabel#pageTitle {{
#         font-size: 24px;
#         font-weight: bold;
#         color: {COLORS['text_primary']};
#         padding: 24px;
#     }}
#     QLabel#statsValue {{
#         font-size: 36px;
#         font-weight: bold;
#         color: {COLORS['accent']};
#     }}
#     QLabel#statsLabel {{
#         font-size: 12px;
#         color: {COLORS['text_secondary']};
#     }}
#     QWidget.statsCard {{
#         background-color: {COLORS['bg_secondary']};
#         border-radius: 12px;
#         border: 1px solid {COLORS['input_border']};
#         padding: 20px;
#     }}
#     QPushButton#logoutButton {{
#         background-color: transparent;
#         color: {COLORS['error']};
#         border: 1px solid {COLORS['error']};
#         border-radius: {COLORS['border_radius']};
#         padding: 8px 16px;
#         font-size: 13px;
#     }}
#     QPushButton#logoutButton:hover {{
#         background-color: {COLORS['error']};
#         color: white;
#     }}
# """

PRIMARY = "#2563EB"
PRIMARY_HOVER = "#1D4ED8"

SUCCESS = "#22C55E"
ERROR = "#EF4444"

BACKGROUND = "#F8FAFC"
CARD = "#FFFFFF"

TEXT = "#1F2937"
TEXT_LIGHT = "#6B7280"

INPUT_BORDER = "#CBD5E1"

FONT = "Segoe UI"


LOGIN_STYLE = f"""
QWidget {{
    background-color: {BACKGROUND};
    font-family: {FONT};
}}

QLabel {{
    color: {TEXT};
}}

QLineEdit {{

    border:2px solid {INPUT_BORDER};

    border-radius:10px;

    padding:12px;

    font-size:14px;

    background:white;
}}

QLineEdit:focus {{

    border:2px solid {PRIMARY};

}}

QPushButton {{

    background:{PRIMARY};

    color:white;

    border:none;

    border-radius:10px;

    padding:14px;

    font-size:15px;

    font-weight:bold;
}}

QPushButton:hover {{

    background:{PRIMARY_HOVER};

}}
"""

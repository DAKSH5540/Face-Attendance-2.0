# """
# Dashboard window shown after successful login.
# """

# from PySide6.QtCore import Qt, Signal
# from PySide6.QtWidgets import (
#     QWidget,
#     QVBoxLayout,
#     QHBoxLayout,
#     QLabel,
#     QPushButton,
#     QStackedWidget,
#     QSpacerItem,
#     QSizePolicy,
#     QFrame,
# )

# from ui.styles import DASHBOARD_STYLE


# class StatsCard(QWidget):
#     """A small card that displays a metric value and label."""

#     def __init__(self, value: str, label: str, parent=None):
#         super().__init__(parent)
#         self.setProperty("class", "statsCard")
#         self.setObjectName("statsCard")

#         layout = QVBoxLayout(self)
#         layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
#         layout.setContentsMargins(24, 20, 24, 20)

#         value_label = QLabel(value)
#         value_label.setObjectName("statsValue")
#         value_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
#         layout.addWidget(value_label)

#         text_label = QLabel(label)
#         text_label.setObjectName("statsLabel")
#         text_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
#         layout.addWidget(text_label)

#         self.setStyleSheet("""
#             QWidget {
#                 background-color: #16213e;
#                 border-radius: 12px;
#                 border: 1px solid #2a3a5c;
#             }
#         """)
#         self.setMinimumWidth(180)
#         self.setFixedHeight(120)

#     def update_value(self, value: str):
#         """Update the displayed metric value."""
#         for child in self.findChildren(QLabel):
#             if child.objectName() == "statsValue":
#                 child.setText(value)
#                 break


# class DashboardWindow(QWidget):
#     """Main dashboard widget with sidebar navigation."""

#     logout_requested = Signal()

#     def __init__(self, auth_api, parent=None):
#         super().__init__(parent)
#         self.auth_api = auth_api
#         self.setStyleSheet(DASHBOARD_STYLE)
#         self._setup_ui()

#     def _setup_ui(self):
#         main_layout = QHBoxLayout(self)
#         main_layout.setContentsMargins(0, 0, 0, 0)
#         main_layout.setSpacing(0)

#         # -- Sidebar --
#         sidebar = QWidget()
#         sidebar.setObjectName("sidebar")
#         sidebar.setFixedWidth(240)
#         sidebar_layout = QVBoxLayout(sidebar)
#         sidebar_layout.setContentsMargins(0, 0, 0, 0)
#         sidebar_layout.setSpacing(0)

#         # App title in sidebar
#         app_title = QLabel("📋 Face Attendance")
#         app_title.setObjectName("welcomeLabel")
#         sidebar_layout.addWidget(app_title)

#         # Navigation section label
#         nav_label = QLabel("NAVIGATION")
#         nav_label.setObjectName("sidebarTitle")
#         sidebar_layout.addWidget(nav_label)

#         # Nav buttons
#         self.nav_buttons = []
#         nav_items = [
#             ("🏠  Dashboard", "dashboard"),
#             ("👥  Students", "students"),
#             ("📸  Attendance", "attendance"),
#             ("📊  Reports", "reports"),
#             ("⚙️  Settings", "settings"),
#         ]

#         for text, name in nav_items:
#             btn = QPushButton(text)
#             btn.setProperty("class", "navButton")
#             btn.setObjectName(name)
#             btn.setCheckable(True)
#             btn.setCursor(Qt.CursorShape.PointingHandCursor)
#             btn.clicked.connect(lambda checked, n=name: self._on_nav_clicked(n))
#             sidebar_layout.addWidget(btn)
#             self.nav_buttons.append(btn)

#         sidebar_layout.addSpacerItem(
#             QSpacerItem(20, 40, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
#         )

#         # Logout button
#         logout_btn = QPushButton("Logout")
#         logout_btn.setObjectName("logoutButton")
#         logout_btn.setCursor(Qt.CursorShape.PointingHandCursor)
#         logout_btn.clicked.connect(self._on_logout)
#         sidebar_layout.addWidget(logout_btn)
#         sidebar_layout.addSpacing(16)

#         main_layout.addWidget(sidebar)

#         # -- Content Area --
#         content_area = QWidget()
#         content_area.setObjectName("contentArea")
#         content_layout = QVBoxLayout(content_area)
#         content_layout.setContentsMargins(0, 0, 0, 0)

#         self.stacked = QStackedWidget()
#         content_layout.addWidget(self.stacked)

#         # Dashboard page
#         self.stacked.addWidget(self._create_dashboard_page())
#         # Placeholder pages
#         for label in ["Students", "Attendance", "Reports", "Settings"]:
#             self.stacked.addWidget(self._create_placeholder_page(label))

#         main_layout.addWidget(content_area)

#         # Select the first nav button by default
#         if self.nav_buttons:
#             self.nav_buttons[0].setChecked(True)

#     def _create_dashboard_page(self) -> QWidget:
#         """Create the main dashboard overview page."""
#         page = QWidget()
#         layout = QVBoxLayout(page)
#         layout.setContentsMargins(32, 24, 32, 24)
#         layout.setSpacing(24)

#         # Header
#         header = QLabel("Dashboard Overview")
#         header.setObjectName("pageTitle")
#         layout.addWidget(header)

#         # Stats row
#         stats_layout = QHBoxLayout()
#         stats_layout.setSpacing(16)

#         self.total_students_card = StatsCard("—", "Total Students")
#         self.today_attendance_card = StatsCard("—", "Today's Attendance")
#         self.registered_faces_card = StatsCard("—", "Registered Faces")

#         stats_layout.addWidget(self.total_students_card)
#         stats_layout.addWidget(self.today_attendance_card)
#         stats_layout.addWidget(self.registered_faces_card)
#         stats_layout.addStretch()

#         layout.addLayout(stats_layout)

#         # Spacer
#         layout.addStretch()

#         return page

#     def _create_placeholder_page(self, title: str) -> QWidget:
#         """Create a placeholder page for future features."""
#         page = QWidget()
#         layout = QVBoxLayout(page)
#         layout.setContentsMargins(32, 24, 32, 24)

#         header = QLabel(title)
#         header.setObjectName("pageTitle")
#         layout.addWidget(header)

#         coming_soon = QLabel("This section is under development.")
#         coming_soon.setStyleSheet("color: #a0a0b0; font-size: 16px; padding: 24px;")
#         layout.addWidget(coming_soon)

#         layout.addStretch()
#         return page

#     def _on_nav_clicked(self, name: str):
#         """Handle sidebar navigation button clicks."""
#         nav_map = {
#             "dashboard": 0,
#             "students": 1,
#             "attendance": 2,
#             "reports": 3,
#             "settings": 4,
#         }
#         index = nav_map.get(name, 0)
#         self.stacked.setCurrentIndex(index)

#         # Update checked states
#         for btn in self.nav_buttons:
#             btn.setChecked(btn.objectName() == name)

#     def _on_logout(self):
#         """Handle logout button click."""
#         self.auth_api.logout()
#         self.logout_requested.emit()

from controllers.dashboard_controller import DashboardController

success, data = DashboardController.load_dashboard()

print(success)
print(data)

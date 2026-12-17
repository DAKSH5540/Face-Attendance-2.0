from api.dashboard_api import DashboardAPI


class DashboardController:

    @staticmethod
    def load_dashboard():

        response = DashboardAPI.get_dashboard()

        if response.status_code == 200:
            return True, response.json()

        return False, response.text

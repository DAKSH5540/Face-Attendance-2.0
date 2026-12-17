import requests
from config import BASE_URL
from core.session import Session


class DashboardAPI:

    @staticmethod
    def get_dashboard():

        response = requests.get(
            f"{BASE_URL}/dashboard",
            headers={"Authorization": f"Bearer {Session.token}"},
        )

        return response

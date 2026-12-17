from pydantic import BaseModel


class RecentAttendance(BaseModel):
    student_name: str
    check_in_time: str


class DashboardResponse(BaseModel):
    students: int
    today_attendance: int
    registered_faces: int
    unknown_faces: int
    recent_attendance: list[RecentAttendance]

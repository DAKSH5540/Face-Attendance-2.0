from fastapi import FastAPI

app = FastAPI(
    title="Face Attendance System",
    version="1.0.0"
)

@app.get("/")
def root():
    return {
        "status": "running",
        "message": "Face Attendance API"
    }
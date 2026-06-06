# Backend API Service

This is the backend server for the Face Attendance System. It provides REST APIs for managing user profiles, face encodings, and logging attendance.

## Technologies
- **Framework:** FastAPI / Uvicorn
- **ORM:** SQLAlchemy
- **Face Recognition:** face_recognition (dlib-based)

## Getting Started

1. Set up the Python virtual environment and install dependencies from the root directory.
2. Run the application:
   ```bash
   uvicorn main:app --reload
   ```

# Face Attendance System

A comprehensive, automated attendance tracking system utilizing face recognition. This repository contains the backend APIs, desktop client application, database management tools, documentation, tests, and deployment configurations.

## Repository Structure

```text
face-attendance/
├── backend/            # API server (FastAPI/Flask) for processing face recognition & managing data
├── desktop-app/        # Desktop client application for capturing video feeds and logging attendance
├── database/           # Database schemas, migrations, and initialization scripts
├── docs/               # System documentation, design diagrams, and user guides
├── tests/              # Automated unit and integration tests
├── deployment/         # Docker files, docker-compose, and deployment manifests
├── README.md           # Project documentation and getting started guide
├── .gitignore          # Git ignore file
└── requirements.txt    # Python dependencies for the project
```

## Getting Started

### Prerequisites

- Python 3.9+
- OpenCV and CMake (for dlib/face_recognition compiler dependencies)
- SQLite / PostgreSQL

### Installation

1. Clone the repository:
   ```bash
   git clone <repository-url>
   cd face-attendance
   ```

2. Create a virtual environment and activate it:
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

3. Install the dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Development and Running

### Backend
For more details on running the backend service, please refer to the README in the [backend/](file:///Users/daksh320/.gemini/antigravity/scratch/face-attendance/backend) directory.

### Desktop Client
For more details on running the desktop attendance client, refer to the README in the [desktop-app/](file:///Users/daksh320/.gemini/antigravity/scratch/face-attendance/desktop-app) directory.

### Database
Database initialization and migrations can be found in the [database/](file:///Users/daksh320/.gemini/antigravity/scratch/face-attendance/database) directory.

## License
[MIT License](LICENSE)

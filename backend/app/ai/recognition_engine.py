import argparse
import ast
import os
from typing import Optional

import cv2
import face_recognition
import numpy as np
from app.database.database import SessionLocal
from app.models.face_embedding import FaceEmbedding
from app.models.institute import Institute
from app.models.student import Student
from app.services.attendance_service import mark_attendance
from sqlalchemy.orm import Session

THRESHOLD = 0.50


def _validate_institute_id(institute_id: int) -> None:
    if (
        institute_id is None
        or isinstance(institute_id, bool)
        or not isinstance(institute_id, int)
        or institute_id <= 0
    ):
        raise ValueError("A valid positive integer institute_id is required")


def load_embeddings(
    institute_id: int,
    db: Optional[Session] = None,
) -> list[FaceEmbedding]:
    """Load active face embeddings for active students of an approved institute."""
    _validate_institute_id(institute_id)

    own_session = db is None
    session = SessionLocal() if own_session else db
    try:
        institute = (
            session.query(Institute)
            .filter(Institute.id == institute_id)
            .first()
        )
        if not institute or institute.status != "APPROVED":
            raise ValueError("Institute not found or not approved")

        embeddings = (
            session.query(FaceEmbedding)
            .join(
                Student,
                (Student.id == FaceEmbedding.student_id)
                & (Student.institute_id == FaceEmbedding.institute_id),
            )
            .filter(
                FaceEmbedding.institute_id == institute_id,
                FaceEmbedding.is_active == True,
                Student.institute_id == institute_id,
                Student.status == "ACTIVE",
            )
            .all()
        )
        return embeddings
    finally:
        if own_session:
            session.close()


def get_live_embedding():
    cap = cv2.VideoCapture(0)

    while True:

        ret, frame = cap.read()

        if not ret:
            break

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

        locations = face_recognition.face_locations(rgb)

        if len(locations) == 1:

            encodings = face_recognition.face_encodings(rgb, locations)

            cap.release()
            cv2.destroyAllWindows()

            return encodings[0]

        cv2.imshow("Recognition Camera", frame)

        if cv2.waitKey(1) & 0xFF == ord("q"):
            break

    cap.release()
    cv2.destroyAllWindows()

    return None


def recognize_student(
    live_embedding,
    embeddings,
    institute_id: int,
):
    _validate_institute_id(institute_id)

    best_distance = float("inf")
    best_student = None

    for record in embeddings:
        if record.institute_id != institute_id:
            raise ValueError(
                "Cross-institute embedding detected in recognition session"
            )

        stored_embedding = np.array(
            ast.literal_eval(record.embedding), dtype=np.float64
        )

        distance = face_recognition.face_distance([stored_embedding], live_embedding)[0]

        print(f"Student {record.student_id} -> Distance: {distance:.4f}")

        if distance < best_distance:
            best_distance = distance
            best_student = record.student_id

    return best_student, best_distance


def recognize_and_mark_attendance(
    institute_id: int,
    live_embedding,
    db: Optional[Session] = None,
    threshold: float = THRESHOLD,
) -> dict:
    """Recognize a live embedding within one institute and mark attendance."""
    _validate_institute_id(institute_id)
    embeddings = load_embeddings(institute_id, db=db)
    student_id, distance = recognize_student(
        live_embedding, embeddings, institute_id=institute_id
    )

    if student_id is None or distance >= threshold:
        return {
            "recognized": False,
            "student_id": student_id,
            "distance": distance,
            "message": "Unknown Person",
        }

    result = mark_attendance(student_id, db=db, institute_id=institute_id)
    return {
        "recognized": True,
        "student_id": student_id,
        "distance": distance,
        **result,
    }


def _resolve_cli_institute_id() -> int:
    parser = argparse.ArgumentParser(description="Run local face recognition session")
    parser.add_argument(
        "--institute-id",
        type=int,
        default=None,
        help="Approved institute ID for this recognition session",
    )
    args = parser.parse_args()
    raw_id = args.institute_id
    if raw_id is None:
        env_val = os.getenv("RECOGNITION_INSTITUTE_ID")
        if env_val is not None and env_val.strip():
            raw_id = int(env_val)
    _validate_institute_id(raw_id)
    return raw_id


if __name__ == "__main__":
    session_institute_id = _resolve_cli_institute_id()
    embeddings = load_embeddings(session_institute_id)

    print(f"Institute {session_institute_id} Embeddings: {len(embeddings)}")

    live_embedding = get_live_embedding()

    if live_embedding is None:
        print("No face detected")
    else:
        student_id, distance = recognize_student(
            live_embedding, embeddings, institute_id=session_institute_id
        )

        print("\nRecognition Result")
        print("------------------")
        print(f"Student ID: {student_id}")
        print(f"Distance: {distance:.4f}")

        if student_id is not None and distance < THRESHOLD:
            print("Face Recognized")
            result = mark_attendance(student_id, institute_id=session_institute_id)
            print(result["message"])
        else:
            print("Unknown Person")

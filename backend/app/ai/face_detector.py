import cv2
import face_recognition
from app.ai.quality_checker import check_blur, check_brightness


def validate_single_face(face_locations):

    count = len(face_locations)

    if count == 0:
        return False, "No face detected"

    if count > 1:
        return False, "Multiple faces detected"

    return True, "Valid"


def detect_faces():

    cap = cv2.VideoCapture(0)

    while True:

        ret, frame = cap.read()

        if not ret:
            break

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)

        faces = face_recognition.face_locations(rgb)

        count = len(faces)
        is_valid, message = validate_single_face(faces)
        brightness_ok, brightness_msg = check_brightness(frame)

        blur_ok, blur_msg = check_blur(frame)

        cv2.putText(
            frame,
            brightness_msg,
            (20, 120),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

        cv2.putText(
            frame, blur_msg, (20, 160), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2
        )
        cv2.putText(
            frame, message, (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2
        )

        text = f"Faces Detected: {count}"

        cv2.putText(frame, text, (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)

        for top, right, bottom, left in faces:

            cv2.rectangle(frame, (left, top), (right, bottom), (0, 255, 0), 2)

        cv2.imshow("Face Detector", frame)

        if cv2.waitKey(1) == ord("q"):
            break

    cap.release()

    cv2.destroyAllWindows()


if __name__ == "__main__":
    detect_faces()


def validate_single_face(face_locations):

    count = len(face_locations)

    if count == 0:
        return False, "No face detected"

    if count > 1:
        return False, "Multiple faces detected"

    return True, "Valid"

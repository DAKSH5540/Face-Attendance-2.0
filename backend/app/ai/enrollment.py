import os

import cv2
import requests


def create_student_folder(student_id):

    folder = f"enrollment_images/student_{student_id}"

    os.makedirs(folder, exist_ok=True)

    return folder


def save_image(frame, folder, image_number):

    path = f"{folder}/image_{image_number}.jpg"

    cv2.imwrite(path, frame)

    print(f"Saved {path}")


def capture_images(student_id):

    folder = create_student_folder(student_id)

    cap = cv2.VideoCapture(0)

    image_count = 0

    while True:

        ret, frame = cap.read()

        if not ret:
            break

        cv2.putText(
            frame,
            f"Images Captured: {image_count}/5",
            (20, 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

        cv2.putText(
            frame,
            "Press C to Capture",
            (20, 80),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2,
        )

        cv2.imshow("Enrollment", frame)

        key = cv2.waitKey(1)

        if key == ord("c"):

            image_count += 1

            save_image(frame, folder, image_count)

        if image_count == 5:
            break

        if key == ord("q"):
            break

    cap.release()

    cv2.destroyAllWindows()

    print("Enrollment Complete")


import requests


def register_face_embedding(student_id, embedding):

    payload = {
        "student_id": student_id,
        "embedding": str(embedding.tolist()),
        "image_count": 5,
    }

    print("Embedding Length:", len(embedding))
    print("First 5 values:", embedding[:5])

    response = requests.post("http://127.0.0.1:8000/api/v1/face/register", json=payload)

    print("Status Code:", response.status_code)
    print("Response:", response.json())


if __name__ == "__main__":

    capture_images(1)

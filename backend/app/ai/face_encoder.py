import face_recognition
import numpy as np


def generate_embedding(image_path):

    image = face_recognition.load_image_file(image_path)

    encodings = face_recognition.face_encodings(image)

    if len(encodings) == 0:

        raise Exception("No face found in image")

    return encodings[0]


def generate_average_embedding(student_id):

    embeddings = []

    for i in range(1, 6):

        image_path = f"enrollment_images/student_{student_id}/image_{i}.jpg"

        embedding = generate_embedding(image_path)

        embeddings.append(embedding)

    average_embedding = np.mean(embeddings, axis=0)
    if average_embedding.shape != (128,) or not np.isfinite(average_embedding).all():
        raise ValueError("Generated face embedding must be a finite 128-dimensional vector")

    return average_embedding


from app.ai.enrollment import (
    register_face_embedding
)

if __name__ == "__main__":

    embedding = (
        generate_average_embedding(1)
    )

    register_face_embedding(
        1,
        embedding
    )

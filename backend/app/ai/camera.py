import cv2


def test_camera():

    cap = cv2.VideoCapture(0)

    if not cap.isOpened():

        print("Camera not accessible")
        return

    print("Camera started successfully")

    while True:

        ret, frame = cap.read()

        if not ret:
            break

        cv2.imshow("Face Attendance Camera", frame)

        key = cv2.waitKey(1)

        if key == ord("q"):
            break

    cap.release()

    cv2.destroyAllWindows()


if __name__ == "__main__":
    test_camera()

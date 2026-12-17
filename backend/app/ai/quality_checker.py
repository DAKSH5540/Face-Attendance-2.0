import cv2
import numpy as np


def check_brightness(frame):

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    brightness = np.mean(gray)

    if brightness < 50:
        return False, "Too Dark"

    return True, "Brightness OK"


def check_blur(frame):

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    blur_score = cv2.Laplacian(gray, cv2.CV_64F).var()
    print("Blur Score:", blur_score)
    if blur_score < 100:
        return False, "Image Blurry"

    return True, "Sharp Image"

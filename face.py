"""Decode a bounded JPEG in memory. No raw image is persisted."""
import base64
from io import BytesIO

import numpy as np
from PIL import Image


def extract_face(data_url):
    header, _, payload = data_url.partition(",")
    if header != "data:image/jpeg;base64" or len(payload) > 1_500_000:
        raise ValueError("Expected a camera JPEG")
    with Image.open(BytesIO(base64.b64decode(payload, validate=True)), formats=["JPEG"]) as image:
        if image.width * image.height > 2_100_000:
            raise ValueError("Frame too large")
        frame = np.asarray(image.convert("RGB"))[:, :, ::-1].copy()

    from deepface import DeepFace

    faces = DeepFace.extract_faces(
        img_path=frame, detector_backend="opencv", enforce_detection=True,
        color_face="bgr", normalize_face=False, anti_spoofing=True,
    )
    if len(faces) != 1 or faces[0].get("is_real") is not True:
        raise ValueError("Expected one live face")
    # Use the same checked crop, without a second face selection.
    result = DeepFace.represent(img_path=faces[0]["face"], model_name="Facenet",
                                detector_backend="skip")
    return result[0]["embedding"]
